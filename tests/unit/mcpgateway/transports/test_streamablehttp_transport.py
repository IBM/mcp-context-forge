# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/transports/test_streamablehttp_transport.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for **mcpgateway.transports.streamablehttp_transport**
Author: Mihai Criveti

Focus areas
-----------
* **InMemoryEventStore** - storing, replaying, and eviction when the per-stream
  max size is reached.
* **streamable_http_auth** - behaviour on happy path (valid Bearer token) and
  when verification fails (returns 401 and False).

No external MCP server is started; we test the isolated utility pieces that
have no heavy dependencies.
"""

# Future
from __future__ import annotations

# Standard
import asyncio
import collections
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import time
from types import SimpleNamespace
from typing import List
from unittest.mock import AsyncMock, MagicMock, Mock, patch, PropertyMock

# Third-Party
import anyio
from cpex.framework import PluginViolationError
from cpex.framework.models import PluginViolation
import anyio
from fastapi import HTTPException
import httpx
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS
from mcp.shared.exceptions import MCPError
from mcp.shared.subscriptions import SUBSCRIPTION_ID_META_KEY
import mcp_types as types
from mcp_types import PromptArgument
import meteorjson as orjson
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from starlette.types import Scope

# First-Party
from mcpgateway.db import A2AAgent, Base, Server, Tool
from mcpgateway.middleware.forwarded_host import ForwardedOriginMiddleware
from mcpgateway.services.mcp_apps import MCP_UI_EXTENSION

# ---------------------------------------------------------------------------
# Import module under test - we only need the specific classes / functions
# ---------------------------------------------------------------------------
from mcpgateway.services.oauth_manager import OAuthEnforcementUnavailableError, OAuthRequiredError
from mcpgateway.services.prompt_service import PromptNotFoundError, PromptUpstreamError, PromptValidationError
from mcpgateway.services.resource_service import ResourceNotFoundError, ResourceUpstreamError
from mcpgateway.services.tool_service import ToolInputRequired, ToolInvocationError, ToolNotFoundError, ToolService
from mcpgateway.transports import streamablehttp_transport as tr  # noqa: E402
from mcpgateway.transports.streamablehttp_transport import (
    _MCPGATEWAY_CONTEXT_KEY,
    call_tool,
    get_prompt,
    list_prompts,
    list_resources,
    list_tools,
    prompt_service,
    read_resource,
    resource_service,
    server_id_var,
    tool_service,
    user_context_var,
)

InMemoryEventStore = tr.InMemoryEventStore  # alias
streamable_http_auth = tr.streamable_http_auth
SessionManagerWrapper = tr.SessionManagerWrapper


@pytest.mark.parametrize(
    ("url", "allow_localhost", "expected"),
    [
        ("http://localhost:8080", True, ["http://localhost:8080"]),
        ("http://localhost:8080", False, []),
        ("http://127.0.0.1:8080", True, ["http://127.0.0.1:8080"]),
        ("http://[::1]:8080", True, ["http://[::1]:8080"]),
        ("http://example.com", True, []),
        ("http://localhost:abc", True, []),
        ("https://issuer.example.com", False, ["https://issuer.example.com"]),
        ("https://", False, []),
    ],
)
def test_resolve_authorization_servers_local_http_policy(monkeypatch, url, allow_localhost, expected):
    """Allow HTTP issuers only for loopback hosts when explicitly enabled."""
    monkeypatch.setattr(tr.settings, "ssrf_allow_localhost", allow_localhost)
    assert tr._resolve_authorization_servers({"authorization_servers": [url]}) == expected
    assert tr._resolve_authorization_servers({"authorization_server": url}) == expected


def _read_content(result):
    """Return the first read-resource content payload (text str or raw blob bytes)."""
    assert isinstance(result, list)
    assert len(result) == 1
    item = result[0]
    text = getattr(item, "text", None)
    if text is not None:
        return text
    blob = getattr(item, "blob", None)
    if isinstance(blob, str):
        # Standard
        import base64  # pylint: disable=import-outside-toplevel

        return base64.b64decode(blob)
    return blob


def test_truthy_is_error_recognizes_snake_and_camel_case_flags():
    """``_truthy_is_error`` must support gateway and MCP SDK result shapes."""
    assert tr._truthy_is_error(SimpleNamespace(is_error=True)) is True
    assert tr._truthy_is_error(SimpleNamespace(isError=True)) is True
    assert tr._truthy_is_error(SimpleNamespace(is_error=False, isError=False)) is False
    assert tr._truthy_is_error(SimpleNamespace(is_error=1, isError="true")) is False


def test_streamable_server_capabilities_advertise_mcp_apps(monkeypatch):
    """Streamable HTTP initialize capabilities include MCP Apps when enabled."""
    monkeypatch.setattr("mcpgateway.services.mcp_apps.settings.mcpgateway_mcp_apps_enabled", True)

    token = user_context_var.set({"email": "admin@example.com", "is_admin": True})
    try:
        server = tr.ContextForgeMCPServer("test-server")
        capabilities = server.get_capabilities()
    finally:
        user_context_var.reset(token)

    assert MCP_UI_EXTENSION in capabilities.extensions


@pytest.mark.parametrize("protocol_version", MODERN_PROTOCOL_VERSIONS)
def test_streamable_server_capabilities_hide_logging_for_modern_protocols(protocol_version):
    """Modern capability derivation does not advertise deprecated logging."""
    capabilities = tr.mcp_app.get_capabilities(protocol_version=protocol_version)

    assert capabilities.logging is None


@pytest.mark.parametrize("protocol_version", (*HANDSHAKE_PROTOCOL_VERSIONS, None, "1999-01-01"))
def test_streamable_server_capabilities_keep_logging_for_legacy_protocols(protocol_version):
    """Legacy, absent, and unknown protocol versions keep the logging capability."""
    capabilities = tr.mcp_app.get_capabilities(protocol_version=protocol_version)

    assert isinstance(capabilities.logging, types.LoggingCapability)


def test_streamable_server_capabilities_modern_keep_mcp_apps_and_hide_logging(monkeypatch):
    """Modern capability derivation keeps MCP Apps extensions and hides logging."""
    monkeypatch.setattr("mcpgateway.services.mcp_apps.settings.mcpgateway_mcp_apps_enabled", True)

    token = user_context_var.set({"email": "admin@example.com", "is_admin": True})
    try:
        capabilities = tr.mcp_app.get_capabilities(protocol_version="2026-07-28")
    finally:
        user_context_var.reset(token)

    assert capabilities.extensions is not None
    assert MCP_UI_EXTENSION in capabilities.extensions
    assert capabilities.logging is None


async def test_streamable_server_discover_omits_logging_key_for_modern_protocol():
    """Modern server/discover omits the logging key from the serialized result."""
    async with Client(tr.mcp_app, mode="2026-07-28", cache=None) as modern_client:
        raw_result = await modern_client.session.send_discover("2026-07-28")

    assert "tools" in raw_result["capabilities"]
    assert "logging" not in raw_result["capabilities"]


@pytest.mark.parametrize("mode", ("legacy", "2026-07-28"))
@pytest.mark.parametrize(
    "resolved_server_id, resolved_text, expected",
    [
        pytest.param("default_server_id", "unused", tr.DEFAULT_SERVER_INSTRUCTIONS, id="unscoped-sends-default-text"),
        pytest.param("srv-1", "Call the clock tools in UTC.", "Call the clock tools in UTC.", id="scoped-sends-resolved-text"),
        pytest.param("srv-1", None, None, id="scoped-with-no-text-omits-field"),
    ],
)
async def test_handshake_instructions_follow_the_server_scope_in_both_protocol_eras(monkeypatch, mode, resolved_server_id, resolved_text, expected):
    """Legacy ``initialize`` and modern ``server/discover`` carry the same ``instructions`` for one scope."""
    monkeypatch.setattr(tr, "_resolve_request_context", AsyncMock(return_value=(resolved_server_id, {}, {})))
    resolve = AsyncMock(return_value=resolved_text)
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.resolve_instructions", resolve)

    async with Client(tr.mcp_app, mode=mode, cache=None) as client:
        if mode == "legacy":
            assert client.instructions == expected
        else:
            discovered = await client.session.send_discover("2026-07-28")
            assert discovered.get("instructions") == expected

    if resolved_server_id == "default_server_id":
        resolve.assert_not_awaited()
    else:
        # Caller passes user_email and token_teams derived from the request user_context.
        resolve.assert_awaited_with("srv-1", user_email=None, token_teams=[])


async def test_legacy_initialize_middleware_leaves_other_methods_untouched():
    """Only ``initialize`` answers get new ``instructions``."""
    call_next = AsyncMock(return_value={"tools": []})
    result = await tr._legacy_initialize_instructions(SimpleNamespace(method="tools/list"), call_next)  # pylint: disable=protected-access

    assert result == {"tools": []}


def test_streamable_server_app_info():
    """Verify that mcp_app is constructed with settings.app_name and __version__."""
    from mcpgateway import __version__
    from mcpgateway.config import settings

    assert tr.mcp_app.name == settings.app_name
    assert tr.mcp_app.version == __version__


async def test_streamable_server_stamps_server_info_on_modern_requests(monkeypatch):
    """Verify that modern requests receive stamped serverInfo in result._meta."""
    from mcpgateway import __version__
    from mcpgateway.config import settings

    monkeypatch.setattr(tr, "list_catalog_page", AsyncMock(return_value={"tools": [], "nextCursor": "next-page"}))
    async with Client(tr.mcp_app, mode="2026-07-28", cache=None) as modern_client:
        res = await modern_client.list_tools()
        assert res.next_cursor == "next-page"
        meta = getattr(res, "meta", None)
        assert meta is not None
        assert "io.modelcontextprotocol/serverInfo" in meta
        server_info = meta["io.modelcontextprotocol/serverInfo"]
        assert server_info["name"] == settings.app_name
        assert server_info["version"] == __version__


# ---------------------------------------------------------------------------
# InMemoryEventStore tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_store_store_and_replay():
    store = InMemoryEventStore(max_events_per_stream=10)
    stream_id = "abc"

    # store two events
    eid1 = await store.store_event(stream_id, {"id": 1})
    eid2 = await store.store_event(stream_id, {"id": 2})

    sent: List[tr.EventMessage] = []

    async def collector(msg):
        sent.append(msg)

    returned_stream = await store.replay_events_after(eid1, collector)

    assert returned_stream == stream_id
    # Only the *second* event is replayed
    assert len(sent) == 1 and sent[0].message["id"] == 2
    assert sent[0].event_id == eid2


@pytest.mark.asyncio
async def test_event_store_eviction():
    """Oldest event should be evicted once per-stream limit is exceeded."""
    store = InMemoryEventStore(max_events_per_stream=1)
    stream_id = "s"

    eid_old = await store.store_event(stream_id, {"x": "old"})
    # Second insert causes eviction of the first (deque maxlen = 1)
    await store.store_event(stream_id, {"x": "new"})

    # The evicted event ID should no longer be replayable
    sent: List[tr.EventMessage] = []

    async def collector(_):
        sent.append(_)

    result = await store.replay_events_after(eid_old, collector)

    assert result is None  # event no longer known
    assert sent == []  # callback not invoked


@pytest.mark.asyncio
async def test_event_store_store_event_eviction():
    """Eviction removes from event_index as well."""
    store = InMemoryEventStore(max_events_per_stream=2)
    stream_id = "s"
    eid1 = await store.store_event(stream_id, {"id": 1})
    eid2 = await store.store_event(stream_id, {"id": 2})
    eid3 = await store.store_event(stream_id, {"id": 3})  # should evict eid1
    assert eid1 not in store.event_index
    assert eid2 in store.event_index
    assert eid3 in store.event_index


@pytest.mark.asyncio
async def test_event_store_store_event_eviction_none_entry():
    """Eviction branch should tolerate an unexpected None entry in a full buffer."""
    store = InMemoryEventStore(max_events_per_stream=2)
    stream_id = "s"

    # Create a "full" buffer with a None entry at the next eviction index. This can happen if
    # the buffer is manipulated externally or partially initialized.
    store.streams[stream_id] = tr.StreamBuffer(entries=[None, None], start_seq=0, next_seq=2, count=2)

    event_id = await store.store_event(stream_id, {"id": 99})
    assert event_id in store.event_index
    assert store.streams[stream_id].start_seq == 1


@pytest.mark.asyncio
async def test_event_store_replay_events_after_not_found(caplog):
    """replay_events_after returns None and logs if event not found."""
    store = InMemoryEventStore()
    sent = []
    result = await store.replay_events_after("notfound", sent.append)
    assert result is None
    assert sent == []


@pytest.mark.asyncio
async def test_event_store_replay_events_after_multiple():
    """replay_events_after yields all events after the given one."""
    store = InMemoryEventStore(max_events_per_stream=10)
    stream_id = "abc"
    eid1 = await store.store_event(stream_id, {"id": 1})
    eid2 = await store.store_event(stream_id, {"id": 2})
    eid3 = await store.store_event(stream_id, {"id": 3})

    sent = []

    async def collector(msg):
        sent.append(msg)

    await store.replay_events_after(eid1, collector)
    assert len(sent) == 2
    assert sent[0].event_id == eid2
    assert sent[1].event_id == eid3


def test_safe_str_attr_returns_str():
    """_safe_str_attr returns the attribute when it is a string."""
    obj = SimpleNamespace(title="hello")
    assert tr._safe_str_attr(obj, "title") == "hello"


def test_safe_str_attr_returns_none_for_missing():
    """_safe_str_attr returns None when the attribute is absent."""
    obj = SimpleNamespace()
    assert tr._safe_str_attr(obj, "title") is None


def test_safe_str_attr_returns_none_for_non_str():
    """_safe_str_attr returns None when the attribute is not a string (e.g. MagicMock)."""
    obj = MagicMock()
    assert tr._safe_str_attr(obj, "title") is None


def test_get_streamable_http_auth_context_returns_empty_for_non_dict_context():
    """Non-dict auth contexts should not be forwarded to trusted internal hops."""
    token = tr.user_context_var.set("not-a-dict")
    try:
        assert tr.get_streamable_http_auth_context() == {}
    finally:
        tr.user_context_var.reset(token)


def test_get_streamable_http_auth_context_copies_supported_keys_and_lists():
    """Forwarded auth context should copy supported keys and clone list values."""
    original = {
        "email": "user@example.com",
        "teams": ["team-a"],
        "auth_method": "jwt",
        "exp": 1_800_000_000,
        "is_authenticated": True,
        "is_admin": False,
        "token_use": "session",
        "permission_is_admin": True,
        "scoped_permissions": ["tools.read"],
        "scoped_server_id": "srv-1",
        "ignored": "value",
    }
    token = tr.user_context_var.set(original)
    try:
        forwarded = tr.get_streamable_http_auth_context()
    finally:
        tr.user_context_var.reset(token)

    assert forwarded == {
        "email": "user@example.com",
        "teams": ["team-a"],
        "auth_method": "jwt",
        "exp": 1_800_000_000,
        "is_authenticated": True,
        "is_admin": False,
        "token_use": "session",
        "permission_is_admin": True,
        "scoped_permissions": ["tools.read"],
        "scoped_server_id": "srv-1",
    }
    assert forwarded["teams"] is not original["teams"]
    assert forwarded["scoped_permissions"] is not original["scoped_permissions"]


def test_record_mcp_auth_cache_event_swallows_metrics_errors(monkeypatch):
    """Metrics failures must not break MCP auth cache instrumentation."""

    class BrokenCounter:
        def labels(self, **_kwargs):
            raise RuntimeError("metrics down")

    monkeypatch.setattr(tr, "mcp_auth_cache_events_counter", BrokenCounter())

    tr._record_mcp_auth_cache_event("cache_miss")


# ---------------------------------------------------------------------------
# get_db, call_tool & list_tools tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_db_context_manager():
    """Test that get_db yields a db and closes it after use."""
    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal") as mock_session_local:
        mock_db = MagicMock()
        mock_session_local.return_value = mock_db

        # First-Party
        from mcpgateway.transports.streamablehttp_transport import get_db

        async with get_db() as db:
            assert db is mock_db
            mock_db.close.assert_not_called()
        mock_db.close.assert_called_once()


@pytest.mark.asyncio
async def test_call_tool_success(monkeypatch):
    """Test call_tool returns content on success."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "hello"
    # Explicitly set optional metadata to None to avoid MagicMock Pydantic validation issues
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    # Ensure no accidental 'structured_content' MagicMock attribute is present
    mock_result.structured_content = None
    # Prevent model_dump from returning a MagicMock with a 'structuredContent' key
    mock_result.model_dump = lambda by_alias=True: {}

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("mytool", {"foo": "bar"})
    assert isinstance(result, list)
    assert isinstance(result[0], types.TextContent)
    assert result[0].type == "text"
    assert result[0].text == "hello"


@pytest.mark.asyncio
async def test_call_tool_checks_a2a_feature_flag_for_persisted_binding(monkeypatch):
    """Dispatch a linked tool through MCP. Recheck the feature flag on the next call."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    endpoint = "https://agent.example.com"
    agent = A2AAgent(name="test-agent", endpoint_url=endpoint, visibility="public")
    tool = Tool(original_name="a2a-test-agent", url=endpoint, integration_type="A2A", request_type="POST", visibility="public", input_schema={})
    with Session(engine) as db:
        db.add(agent)
        db.flush()
        tool.annotations = {"a2a_agent_id": agent.id}
        agent.tool = tool
        server = Server(name="test-server", visibility="public", tools=[tool])
        db.add(server)
        db.commit()
        tool_name = tool.name
        server_id = server.id

    @asynccontextmanager
    async def get_test_db():
        with Session(engine) as db:
            yield db

    client = AsyncMock()
    client.post.return_value = httpx.Response(200, json={"response": "A2A transport fixture"})

    @asynccontextmanager
    async def stub_http_client(**_kwargs):
        yield client

    service = ToolService()
    monkeypatch.setattr(tr, "get_db", get_test_db)
    monkeypatch.setattr(tr, "tool_service", service)
    monkeypatch.setattr(tr, "_check_streamable_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(service, "_get_plugin_manager", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "_record_tool_metric_by_id", Mock())
    monkeypatch.setattr("mcpgateway.services.tool_service.get_isolated_http_client", stub_http_client)
    pin = AsyncMock(return_value=SimpleNamespace(endpoint_url=endpoint, headers={}, extensions={}))
    monkeypatch.setattr("mcpgateway.services.tool_service.prepare_pinned_a2a_invocation", pin)
    monkeypatch.setattr(tr.settings, "mcpgateway_a2a_enabled", True)
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", False)
    server_token = server_id_var.set(server_id)
    headers_token = tr.request_headers_var.set({"x-mcp-session-id": "fixture-session"})
    context_token = user_context_var.set({"email": "user@example.com", "is_authenticated": True, "teams": [], "scoped_permissions": ["tools.execute"]})
    try:
        result = await call_tool(tool_name, {"query": "hello"})
        assert result[0].text == "A2A transport fixture"

        monkeypatch.setattr(tr.settings, "mcpgateway_a2a_enabled", False)
        denied = await call_tool(tool_name, {"query": "hello"})
        assert denied.is_error is True
        assert denied.content[0].text == f"Unknown tool: {tool_name}"
        client.post.assert_awaited_once()
        pin.assert_awaited_once()
    finally:
        user_context_var.reset(context_token)
        tr.request_headers_var.reset(headers_token)
        server_id_var.reset(server_token)
        engine.dispose()


@pytest.mark.parametrize(
    "value, era, kept",
    [
        pytest.param([1, 2, 3], "2026-07-28", True, id="modern_list"),
        pytest.param("plain text", "2026-07-28", True, id="modern_string"),
        pytest.param(3, "2026-07-28", True, id="modern_number"),
        pytest.param(True, "2026-07-28", True, id="modern_boolean"),
        pytest.param({"a": 1}, "2026-07-28", True, id="modern_object"),
        pytest.param({"a": 1}, "2025-03-26", True, id="legacy_object"),
        pytest.param([1, 2, 3], "2025-03-26", False, id="legacy_list_dropped"),
        pytest.param("plain text", "2025-03-26", False, id="legacy_string_dropped"),
        pytest.param(0, "2025-03-26", False, id="legacy_number_dropped"),
    ],
)
def test_structured_for_caller_follows_the_callers_era(value, era, kept):
    """A 2026-era caller may receive any JSON value as structuredContent; a 2025-era caller only an object, with the data kept as JSON text (issue #6575)."""
    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version=era, meta=None, request=None))
    try:
        content: list = []
        assert tr._structured_for_caller(content, value) == (value if kept else None)
        assert tr._structured_for_caller([], None) is None
    finally:
        tr._v2_request_ctx.reset(token)
    if kept:
        assert content == []
    else:
        assert len(content) == 1 and json.loads(content[0].text) == value


@pytest.mark.parametrize(
    "content, value, appended",
    [
        pytest.param([], [1, 2, 3], True, id="no_text_at_all"),
        pytest.param([types.TextContent(type="text", text="[1, 2, 3]")], [1, 2, 3], False, id="already_carried"),
        pytest.param([types.TextContent(type="text", text="done")], [1, 2, 3], True, id="other_text_only"),
        pytest.param([{"type": "text", "text": "[1,2,3]"}], [1, 2, 3], False, id="dict_block_already_carried"),
    ],
)
def test_legacy_drop_keeps_a_json_text_copy_only_when_missing(content, value, appended):
    """When a non-object is dropped for a legacy caller, its JSON is appended as text unless a text block already holds it."""
    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2025-03-26", meta=None, request=None))
    try:
        before = len(content)
        assert tr._structured_for_caller(content, value) is None
    finally:
        tr._v2_request_ctx.reset(token)
    assert (len(content) == before + 1) is appended
    if appended:
        assert json.loads(content[-1].text) == value


@pytest.mark.parametrize(
    "text, value, carried",
    [
        pytest.param("1", True, False, id="number_text_is_not_true"),
        pytest.param("true", 1, False, id="boolean_text_is_not_one"),
        pytest.param("0", False, False, id="zero_is_not_false"),
        pytest.param("true", True, True, id="boolean_matches"),
        pytest.param("[1]", [True], False, id="nested_list_number_vs_boolean"),
        pytest.param('{"a": 1}', {"a": True}, False, id="nested_object_number_vs_boolean"),
        pytest.param('{"a": [1, true]}', {"a": [1, True]}, True, id="nested_exact_match"),
        pytest.param("1.0", 1, True, id="float_and_int_compare_as_numbers"),
        pytest.param("[1, 2]", [1], False, id="different_length"),
        pytest.param("not json", 1, False, id="unparseable_text"),
    ],
)
def test_text_content_carries_keeps_json_booleans_apart_from_numbers(text, value, carried):
    """The "already carried" check must not let Python's 1 == True make a boolean payload look present as text."""
    assert tr.text_content_carries([types.TextContent(type="text", text=text)], value) is carried


@pytest.mark.parametrize("value", [pytest.param(True, id="true"), pytest.param([True], id="list_of_true"), pytest.param([{"ok": False}], id="list_with_object_with_false")])
def test_legacy_drop_appends_a_boolean_payload_next_to_numeric_text(value):
    """A boolean payload is appended as JSON text even when a numeric text block looks equal under Python equality."""
    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2025-03-26", meta=None, request=None))
    content = [types.TextContent(type="text", text=orjson.dumps(value).decode().replace("true", "1").replace("false", "0"))]
    try:
        assert tr._structured_for_caller(content, value) is None
    finally:
        tr._v2_request_ctx.reset(token)
    assert len(content) == 2
    assert json.loads(content[1].text) == value and type(json.loads(content[1].text)) is type(value)


def test_wire_omits_a_null_structured_content_like_every_sdk_server():
    """The SDK's result serializer drops null fields, so an explicit null structuredContent is absent on the wire (documented in #6575)."""
    # Third-Party
    from mcp.server.runner import _dump_result

    dumped = _dump_result(types.CallToolResult(content=[types.TextContent(type="text", text="null")], structured_content=None))
    assert "structuredContent" not in dumped


@pytest.mark.asyncio
@pytest.mark.parametrize("era, kept", [pytest.param("2026-07-28", True, id="modern"), pytest.param("2025-03-26", False, id="legacy")])
async def test_call_tool_relays_a_list_structured_content_by_era(monkeypatch, era, kept):
    """Local path: a list in structuredContent reaches a modern caller and is dropped for a legacy caller, whose text block keeps the data."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "[1, 2, 3]"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result = MagicMock()
    mock_result.content = [mock_content]
    mock_result.structured_content = [1, 2, 3]
    mock_result.is_error = False
    mock_result.meta = None
    mock_result.model_dump = lambda by_alias=True: {"content": [{"type": "text", "text": "[1, 2, 3]"}], "structuredContent": [1, 2, 3]}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version=era, meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    if kept:
        assert isinstance(result, tuple)
        unstructured, structured = result
        assert structured == [1, 2, 3]
    else:
        assert isinstance(result, list)
        unstructured = result
    assert isinstance(unstructured[0], types.TextContent)
    assert unstructured[0].text == "[1, 2, 3]"


@pytest.mark.asyncio
async def test_call_tool_structured_only_result_keeps_the_data_for_a_legacy_caller(monkeypatch):
    """Local path: a result with no content and a list in structuredContent reaches a legacy caller as a text block with the JSON."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_result = MagicMock()
    mock_result.content = []
    mock_result.structured_content = [1, 2, 3]
    mock_result.is_error = False
    mock_result.meta = None
    mock_result.model_dump = lambda by_alias=True: {"content": [], "structuredContent": [1, 2, 3]}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2025-03-26", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    assert isinstance(result, list) and len(result) == 1
    assert isinstance(result[0], types.TextContent)
    assert json.loads(result[0].text) == [1, 2, 3]


@pytest.mark.asyncio
async def test_call_tool_session_affinity_forwarded_structured_only_result_keeps_the_data_for_a_legacy_caller(monkeypatch):
    """Forwarded path: the owning worker's structured-only result still reaches a legacy caller as JSON text."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})
    era_token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2025-03-26", meta=None, request=None))

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value={"result": {"content": [], "structuredContent": [1, 2, 3]}})
    mock_pool.register_session_mapping = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
    finally:
        tr._v2_request_ctx.reset(era_token)
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)

    assert isinstance(result, list) and len(result) == 1
    assert isinstance(result[0], types.TextContent)
    assert json.loads(result[0].text) == [1, 2, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize("era, kept", [pytest.param("2026-07-28", True, id="modern"), pytest.param("2025-03-26", False, id="legacy")])
async def test_call_tool_session_affinity_forwarded_list_structured_content_by_era(monkeypatch, era, kept):
    """Worker-forwarded path: the same era rule applies to a result another worker produced."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})
    era_token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version=era, meta=None, request=None))

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value={"result": {"content": [{"type": "text", "text": "[1, 2, 3]"}], "structuredContent": [1, 2, 3]}})
    mock_pool.register_session_mapping = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
    finally:
        tr._v2_request_ctx.reset(era_token)
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)

    if kept:
        assert isinstance(result, tuple)
        unstructured, structured = result
        assert structured == [1, 2, 3]
    else:
        assert isinstance(result, list)
        unstructured = result
    assert isinstance(unstructured[0], types.TextContent)
    assert unstructured[0].text == "[1, 2, 3]"


@pytest.mark.asyncio
@pytest.mark.parametrize("era, array_schema_kept", [pytest.param("2026-07-28", True, id="modern"), pytest.param("2025-03-26", False, id="legacy")])
async def test_list_tools_adapter_hides_non_object_output_schemas_from_legacy_callers(monkeypatch, era, array_schema_kept):
    """The 2025 wire rejects a non-object outputSchema in tools/list, so it is omitted for legacy callers and kept for modern ones (issue #6575)."""
    tools = [
        types.Tool(name="numbers", inputSchema={"type": "object"}, outputSchema={"type": "array", "items": {"type": "integer"}}),
        types.Tool(name="record", inputSchema={"type": "object"}, outputSchema={"type": "object", "properties": {"x": {"type": "integer"}}}),
        types.Tool(name="plain", inputSchema={"type": "object"}),
    ]
    monkeypatch.setattr(tr, "_list_catalog_page", AsyncMock(return_value={"tools": tools}))
    monkeypatch.setattr(tr, "_catalog_ttl_ms", AsyncMock(return_value=300_000))

    result = await tr._adapt_list_tools(SimpleNamespace(protocol_version=era, meta=None, request=None))

    by_name = {tool.name: tool for tool in result.tools}
    assert set(by_name) == {"numbers", "record", "plain"}
    assert (by_name["numbers"].output_schema is not None) is array_schema_kept
    assert by_name["record"].output_schema == {"type": "object", "properties": {"x": {"type": "integer"}}}
    assert by_name["plain"].output_schema is None


@pytest.mark.asyncio
async def test_call_tool_with_structured_content(monkeypatch):
    """Test call_tool returns tuple with both unstructured and structured content."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = '{"result": "success"}'
    # Explicitly set optional metadata to None to avoid MagicMock Pydantic validation issues
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]

    # Simulate structured content being present
    mock_structured = {"status": "ok", "data": {"value": 42}}
    mock_result.structured_content = mock_structured
    mock_result.model_dump = lambda by_alias=True: {"content": [{"type": "text", "text": '{"result": "success"}'}], "structuredContent": mock_structured}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("mytool", {"foo": "bar"})

    # When structured content is present, result should be a tuple
    assert isinstance(result, tuple)
    assert len(result) == 2

    # First element should be the unstructured content list
    unstructured, structured = result
    assert isinstance(unstructured, list)
    assert len(unstructured) == 1
    assert isinstance(unstructured[0], types.TextContent)
    assert unstructured[0].text == '{"result": "success"}'

    # Second element should be the structured content dict
    assert isinstance(structured, dict)
    assert structured == mock_structured
    assert structured["status"] == "ok"
    assert structured["data"]["value"] == 42


@pytest.mark.asyncio
async def test_call_tool_empty_dict_structured_content_primary_path(monkeypatch):
    """Regression: empty-dict structuredContent must be preserved on the primary path.

    ``{}`` is falsy in Python. A plain ``if structured:`` gate drops it and
    returns a bare list, which causes the MCP SDK to raise:
    ``RuntimeError: Tool has an output schema but did not return structured content``

    This test exercises the primary (non-forwarded) branch of ``call_tool``
    with ``structured_content={}``.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "ok"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.is_error = False
    mock_result.structured_content = {}
    mock_result.model_dump = lambda by_alias=True: {"content": [{"type": "text", "text": "ok"}], "structuredContent": {}}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("mytool", {})

    assert isinstance(result, tuple), f"Expected tuple, got {type(result)}: {result!r}"
    unstructured, structured = result
    assert isinstance(unstructured, list)
    assert isinstance(unstructured[0], types.TextContent)
    assert unstructured[0].text == "ok"
    assert structured == {}


@pytest.mark.asyncio
async def test_call_tool_session_affinity_forwarded_empty_dict_snake_case_fallback(monkeypatch):
    """Preserve empty structured content from forwarded snake_case fallback."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(
        return_value={"result": {"content": [{"type": "text", "text": "ok"}], "structured_content": {}}}
    )
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, tuple), f"Expected tuple, got {type(result)}: {result!r}"
        unstructured, structured = result
        assert isinstance(unstructured, list)
        assert isinstance(unstructured[0], types.TextContent)
        assert unstructured[0].text == "ok"
        assert structured == {}
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_forwarded_error_keeps_the_result_meta(monkeypatch):
    """A worker-forwarded isError result keeps the error code the owning worker put in _meta."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(
        return_value={"result": {"content": [{"type": "text", "text": "MCP server error: Invalid params"}], "isError": True, "_meta": {"io.contextforge/errorCode": {"code": -32602}}}}
    )
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, types.CallToolResult)
        assert result.is_error is True
        assert result.meta == {"io.contextforge/errorCode": {"code": -32602}}
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_preserves_is_error_for_egress(monkeypatch):
    """Egress regression guard for ContextForge #4202 — local (non-pooled) branch.

    Issue: https://github.com/IBM/mcp-context-forge/issues/4202

    The #4202 fix on the ingress side (see
    ``mcpgateway/services/tool_service.py::_extract_and_validate_structured_content``)
    stops the gateway's own validator from clobbering upstream error
    responses. However, the gateway is itself an MCP *server* to its
    downstream clients, and the MCP Python SDK ships a server-side
    validator in ``mcp.server.lowlevel.server`` that re-runs the
    same check on the way out. When the tool handler returns a bare list
    or tuple and the tool declares an ``outputSchema``, that SDK validator
    fabricates the error message ``"Output validation error: outputSchema
    defined but no structured output returned"`` — re-clobbering the very
    payload the ingress fix just preserved.

    The fix for the egress side is to hand the SDK a fully-formed
    ``types.CallToolResult`` on error responses so the SDK's
    ``isinstance(results, types.CallToolResult)`` short-circuit in
    ``mcp.server.lowlevel.server`` fires and skips validation, preventing
    any re-clobbering. This test pins that contract for the local (non-pooled) branch
    of ``call_tool`` in ``streamablehttp_transport.py``. Successful
    responses intentionally continue to flow through as list/tuple so the
    SDK still enforces ``outputSchema`` for them (tested by the other
    ``test_call_tool_*`` tests in this file that use ``is_error=False``).

    MCP spec references:
    - 2025-11-25 "Error Handling" — error responses do not require
      structured content and must not be cross-validated against
      ``outputSchema``.
    - 2025-11-25 "Output Schema" — governs only successful responses.

    Complements:
    - Ingress-side guard:
      ``tests/unit/mcpgateway/services/test_tool_service_coverage.py::TestExtractAndValidateErrorResponses``
    - Pooled/worker-forwarded branch:
      ``test_call_tool_session_affinity_forwarded_preserves_is_error`` in
      this file.
    - End-to-end verification:
      ``tests/live_gateway/e2e/test_e2e.py::TestToolCalls::test_schema_error_preserves_payload``.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "You cannot send more than 200 points"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.is_error = True
    # Error responses typically carry no structured content, even when the
    # tool declares an outputSchema (per MCP spec, see #4202).
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("mytool", {"foo": "bar"})

    assert isinstance(result, types.CallToolResult)
    assert result.is_error is True
    assert result.structured_content is None
    # The original error text must be preserved verbatim.
    assert result.content[0].text == "You cannot send more than 200 points"


@pytest.mark.asyncio
async def test_call_tool_preserves_is_error_for_direct_proxy_egress(monkeypatch):
    """Regression guard for Codex P1 — direct-proxy egress.

    Before the ``_coerce_to_tool_result`` helper landed, the
    ``is_direct_proxy`` branch at ``tool_service.py`` assigned the
    upstream MCP SDK ``CallToolResult`` (camelCase ``isError``) directly
    to the invocation result. The egress handler's snake-case-only
    ``is_error is True`` check returned ``False`` for those objects and
    error responses fell through to the success branch, where the MCP
    server SDK's validator clobbered the original error text.

    After the helper, ``invoke_tool`` always returns a canonical
    ``ToolResult`` with snake-case ``is_error``, so the egress check
    fires correctly even for direct-proxy error responses. This test
    simulates the post-coercion contract end-to-end: mock
    ``invoke_tool`` to return a ``ToolResult(is_error=True)``, and
    assert the egress wraps in ``CallToolResult(isError=True)`` to
    short-circuit server-side SDK validation (#4202 egress).

    Complements ``test_call_tool_preserves_is_error_for_egress`` which
    covers the same contract via a mock ``MagicMock`` rather than a
    real ``ToolResult``; this variant pins the direct-proxy path
    specifically.
    """
    # First-Party
    from mcpgateway.common.models import TextContent, ToolResult
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    # Real ToolResult — after coercion this is what invoke_tool returns on
    # the direct-proxy path; the egress must pick up its snake-case
    # is_error attribute.
    coerced_result = ToolResult(
        content=[TextContent(type="text", text="You cannot send more than 200 points")],
        is_error=True,
    )

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=coerced_result))

    result = await call_tool("mytool", {"foo": "bar"})

    assert isinstance(result, types.CallToolResult)
    assert result.is_error is True
    assert result.structured_content is None
    assert result.content[0].text == "You cannot send more than 200 points"


@pytest.mark.asyncio
async def test_call_tool_preserves_mcp_sdk_is_error_for_egress(monkeypatch):
    """Regression guard for #4202 when invoke_tool returns MCP SDK camelCase output.

    The live gateway path can receive an MCP SDK ``CallToolResult`` from an
    upstream MCP server. That object exposes the error flag as ``isError``
    rather than the gateway model's ``is_error``. The egress helper must
    recognize the camelCase flag and wrap the response as ``CallToolResult``
    so downstream outputSchema validation is skipped for error responses.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    upstream_error = types.CallToolResult(
        content=[types.TextContent(type="text", text="You cannot send more than 200 points")],
        isError=True,
    )

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=upstream_error))

    result = await call_tool("mytool", {"foo": "bar"})

    assert isinstance(result, types.CallToolResult)
    assert result.is_error is True
    assert result.structured_content is None
    assert result.content[0].text == "You cannot send more than 200 points"


@pytest.mark.asyncio
async def test_call_tool_header_direct_proxy_preserves_is_error(monkeypatch):
    """Regression guard for #4202 on the header-path direct-proxy egress branch.

    ``streamablehttp_transport.call_tool`` has **two** direct-proxy code
    paths that differ in where the decision is made:

    1. **Header path** — this test. When the inbound request carries an
       ``X-Context-Forge-Gateway-Id`` header and the target gateway has
       ``gateway_mode="direct_proxy"``, ``call_tool`` returns the result
       from ``tool_service.invoke_tool_direct`` verbatim to the SDK. Early
       return, no coercion, no egress `is_error` check. The SDK's
       ``isinstance(result, CallToolResult)`` short-circuit at the server
       framework is what preserves ``isError`` downstream.

    2. **Internal flag path** — the existing
       ``test_call_tool_preserves_is_error_for_direct_proxy_egress`` in
       this file. When ``invoke_tool`` chooses direct-proxy *internally*
       (``is_direct_proxy=True`` branch inside the MCP dispatch) it now
       routes its raw ``CallToolResult`` through ``_coerce_to_tool_result``
       so the egress sees a canonical ``ToolResult`` with snake-case
       ``is_error``. That's the Codex P1 fix.

    This test closes the coverage gap for path (1). Without it, a future
    change to the SDK's server-framework short-circuit, or a transport
    refactor that accidentally re-wraps the direct-proxy result before
    returning it, would silently re-introduce the #4202 symptom (error
    payload replaced with ``"Output validation error: outputSchema
    defined but no structured output returned"``) for direct-proxy tools
    with a declared ``outputSchema``. Asserts:

    - ``call_tool`` returns the exact ``CallToolResult`` object produced
      by ``invoke_tool_direct`` (so the SDK short-circuits correctly).
    - ``isError=True`` survives unchanged.
    - The verbatim upstream error text is preserved (no validation-error
      substitution).
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (  # pylint: disable=import-outside-toplevel
        call_tool,
        request_headers_var,
        tool_service,
        types,
        user_context_var,
    )

    # Enable the feature flag that the direct-proxy code path gates on.
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_direct_proxy_enabled", True)

    # Gateway lookup — return a gateway in direct_proxy mode.
    mock_gateway = MagicMock()
    mock_gateway.id = "gw-direct"
    mock_gateway.gateway_mode = "direct_proxy"
    mock_gateway.url = "http://remote.example.com/mcp"

    mock_db = MagicMock()
    mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

    @asynccontextmanager
    async def mock_get_db():
        yield mock_db

    # Upstream response: raw MCP SDK CallToolResult with isError=True and a
    # verbatim error message that must not be clobbered on the way out.
    upstream_error = types.CallToolResult(
        content=[types.TextContent(type="text", text="You cannot send more than 200 points")],
        isError=True,
    )
    mock_invoke_direct = AsyncMock(return_value=upstream_error)

    # Request headers + user context — the header triggers the direct-proxy branch.
    h_token = request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
    u_token = user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True, "is_admin": False})

    try:
        # This test verifies is_error preservation, not RBAC.  Bypass the
        # streamable RBAC check so we exercise the direct-proxy egress path.
        with (
            patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db),
            patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", AsyncMock(return_value=True)),
            patch("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True)),
            patch.object(tool_service, "invoke_tool_direct", mock_invoke_direct),
        ):
            result = await call_tool("mytool", {"foo": "bar"})
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)

    # invoke_tool_direct must have been called — proves we took the header path.
    mock_invoke_direct.assert_called_once()
    call_kwargs = mock_invoke_direct.call_args.kwargs
    assert call_kwargs["gateway_id"] == "gw-direct"
    assert call_kwargs["name"] == "mytool"
    assert call_kwargs["arguments"] == {"foo": "bar"}

    # Early return: the CallToolResult from invoke_tool_direct is returned by
    # identity — the SDK's isinstance(result, CallToolResult) short-circuit is
    # what preserves isError for the downstream client.
    assert result is upstream_error
    assert isinstance(result, types.CallToolResult)
    assert result.is_error is True
    assert result.content[0].text == "You cannot send more than 200 points"


@pytest.mark.asyncio
async def test_call_tool_no_content(monkeypatch, caplog):
    """Test call_tool returns [] and logs warning if no content."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_result.content = []

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        result = await call_tool("mytool", {"foo": "bar"})
        assert result == []
        assert "No content returned by tool: mytool" in caplog.text


@pytest.mark.asyncio
async def test_call_tool_exception(monkeypatch, caplog):
    """Test call_tool re-raises exception after logging for proper MCP SDK error handling."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(side_effect=Exception("fail!")))

    with caplog.at_level("ERROR"):
        with pytest.raises(Exception, match="fail!"):
            await call_tool("mytool", {"foo": "bar"})
        assert "Error calling tool 'mytool': fail!" in caplog.text


@pytest.mark.asyncio
async def test_call_tool_requires_tools_execute_permission(monkeypatch):
    """Authenticated Streamable HTTP calls must enforce tools.execute."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(
            return_value=(
                "server-1",
                {},
                {"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True},
            )
        ),
    )
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=False))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", lambda _headers: None)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock())

    with pytest.raises(PermissionError, match="Access denied"):
        await call_tool("mytool", {"foo": "bar"})

    tool_service.invoke_tool.assert_not_called()


@pytest.mark.asyncio
async def test_validate_streamable_session_access_denies_non_owner(monkeypatch):
    """Session access helper denies non-admin callers for another owner's session."""
    session_registry = MagicMock()
    session_registry.get_session_owner = AsyncMock(return_value="owner@example.com")
    session_registry.session_exists = AsyncMock(return_value=True)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_shared_session_registry", lambda: session_registry)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    allowed, status, detail = await tr._validate_streamable_session_access(
        mcp_session_id="sess-abc",
        user_context={"email": "attacker@example.com", "is_admin": False, "is_authenticated": True},
        rpc_method="ping",
    )

    assert allowed is False
    assert status == 403
    assert "Session access denied" in detail


@pytest.mark.asyncio
async def test_validate_streamable_session_access_fake_session_not_found(monkeypatch):
    """Session access helper returns 404 when no owner exists and session is unknown."""
    session_registry = MagicMock()
    session_registry.get_session_owner = AsyncMock(return_value=None)
    session_registry.session_exists = AsyncMock(return_value=False)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_shared_session_registry", lambda: session_registry)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    allowed, status, detail = await tr._validate_streamable_session_access(
        mcp_session_id="sess-fake",
        user_context={"email": "dev@example.com", "is_admin": False, "is_authenticated": True},
        rpc_method="ping",
    )

    assert allowed is False
    assert status == 404
    assert "Session not found" in detail


@pytest.mark.asyncio
async def test_close_streamable_http_session_removes_registry_and_affinity(monkeypatch):
    """Session close helper should remove registry state and affinity owner mapping."""
    session_registry = MagicMock()
    session_registry.remove_session = AsyncMock(return_value=None)

    mock_affinity = MagicMock()
    mock_affinity.cleanup_session_owner = AsyncMock(return_value=None)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access", AsyncMock(return_value=(True, 200, "")))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_shared_session_registry", lambda: session_registry)

    with patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_affinity):
        status_code, payload = await tr._close_streamable_http_session(
            mcp_session_id="sess-abc",
            user_context={"email": "owner@example.com", "is_authenticated": True},
        )

    assert status_code == 200
    assert payload == {"jsonrpc": "2.0", "result": {}}
    session_registry.remove_session.assert_awaited_once_with("sess-abc")
    mock_affinity.cleanup_session_owner.assert_awaited_once_with("sess-abc")


@pytest.mark.asyncio
async def test_close_streamable_http_session_denied(monkeypatch):
    """Session close helper should return deny payload when ownership check fails."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access", AsyncMock(return_value=(False, 403, "Session access denied")))

    status_code, payload = await tr._close_streamable_http_session(
        mcp_session_id="sess-abc",
        user_context={"email": "attacker@example.com", "is_authenticated": True},
    )

    assert status_code == 403
    assert payload == {"detail": "Session access denied"}


@pytest.mark.asyncio
async def test_close_streamable_http_session_registry_none(monkeypatch):
    """Session close should return 403 when session registry is unavailable."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access", AsyncMock(return_value=(True, 200, "")))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_shared_session_registry", lambda: None)

    status_code, payload = await tr._close_streamable_http_session(
        mcp_session_id="sess-abc",
        user_context={"email": "user@example.com", "is_authenticated": True},
    )

    assert status_code == 403
    assert payload == {"detail": "Session ownership unavailable"}


@pytest.mark.asyncio
async def test_close_streamable_http_session_affinity_runtime_error(monkeypatch):
    """Session close should succeed when affinity cleanup raises RuntimeError (not initialized)."""
    session_registry = MagicMock()
    session_registry.remove_session = AsyncMock(return_value=None)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access", AsyncMock(return_value=(True, 200, "")))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_shared_session_registry", lambda: session_registry)

    with patch("mcpgateway.services.session_affinity.get_session_affinity", side_effect=RuntimeError("not initialized")):
        status_code, payload = await tr._close_streamable_http_session(
            mcp_session_id="sess-abc",
            user_context={"email": "owner@example.com", "is_authenticated": True},
        )

    assert status_code == 200
    assert payload == {"jsonrpc": "2.0", "result": {}}


@pytest.mark.asyncio
async def test_close_streamable_http_session_affinity_generic_error(monkeypatch):
    """Session close should succeed when affinity cleanup raises a non-RuntimeError."""
    session_registry = MagicMock()
    session_registry.remove_session = AsyncMock(return_value=None)

    mock_affinity = MagicMock()
    mock_affinity.cleanup_session_owner = AsyncMock(side_effect=OSError("connection refused"))

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access", AsyncMock(return_value=(True, 200, "")))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_shared_session_registry", lambda: session_registry)

    with patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_affinity):
        status_code, payload = await tr._close_streamable_http_session(
            mcp_session_id="sess-abc",
            user_context={"email": "owner@example.com", "is_authenticated": True},
        )

    assert status_code == 200
    assert payload == {"jsonrpc": "2.0", "result": {}}


@pytest.mark.asyncio
async def test_close_streamable_http_session_remove_fails(monkeypatch):
    """Session close should return 500 when remove_session raises."""
    session_registry = MagicMock()
    session_registry.remove_session = AsyncMock(side_effect=RuntimeError("redis down"))

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access", AsyncMock(return_value=(True, 200, "")))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_shared_session_registry", lambda: session_registry)

    status_code, payload = await tr._close_streamable_http_session(
        mcp_session_id="sess-abc",
        user_context={"email": "user@example.com", "is_authenticated": True},
    )

    assert status_code == 500
    assert payload == {"detail": "Failed to close session"}


@pytest.mark.asyncio
async def test_list_tools_with_server_id(monkeypatch):
    """Test list_tools returns tools for a server_id."""
    mock_db = MagicMock()
    mock_tool = MagicMock()
    mock_tool.name = "t"
    mock_tool.title = "Tool Title"
    mock_tool.description = "desc"
    mock_tool.input_schema = {"type": "object"}
    mock_tool.output_schema = None
    mock_tool.annotations = {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "list_server_tools", AsyncMock(return_value=[mock_tool]))

    # Set authenticated user context to bypass OAuth enforcement
    user_token = user_context_var.set({"is_authenticated": True, "sub": "test@example.com"})
    server_token = server_id_var.set("123")
    result = await list_tools()

    assert isinstance(result, list)
    assert result[0].name == "t"
    assert getattr(result[0], "title", None) == "Tool Title"
    assert result[0].description == "desc"

    server_id_var.reset(server_token)
    user_context_var.reset(user_token)


@pytest.mark.asyncio
async def test_list_tools_no_server_id(monkeypatch):
    """Test list_tools returns tools when no server_id is set."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_tools, server_id_var, tool_service

    mock_db = MagicMock()
    mock_tool = MagicMock()
    mock_tool.name = "t"
    mock_tool.title = "Global Tool Title"
    mock_tool.description = "desc"
    mock_tool.input_schema = {"type": "object"}
    mock_tool.output_schema = None
    mock_tool.annotations = {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "list_tools", AsyncMock(return_value=([mock_tool], None)))

    # Ensure server_id is None
    token = server_id_var.set(None)
    result = await list_tools()
    server_id_var.reset(token)
    assert isinstance(result, list)
    assert result[0].name == "t"
    assert getattr(result[0], "title", None) == "Global Tool Title"
    assert result[0].description == "desc"


@pytest.mark.asyncio
async def test_list_tools_projects_mcp_apps_meta(monkeypatch):
    """Streamable cache-mode tools/list should project stored MCP Apps metadata."""
    mock_db = MagicMock()
    mock_tool = MagicMock()
    mock_tool.name = "open_widget"
    mock_tool.title = "Open Widget"
    mock_tool.description = "Open widget"
    mock_tool.input_schema = {"type": "object"}
    mock_tool.output_schema = None
    mock_tool.annotations = {}
    mock_tool.extension_metadata = {MCP_UI_EXTENSION: {"resourceUri": "ui://widgets/example", "audience": ["model"]}}
    app_only_tool = MagicMock()
    app_only_tool.name = "widget_helper"
    app_only_tool.extension_metadata = {MCP_UI_EXTENSION: {"audience": ["app"]}}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.services.mcp_apps.settings.mcpgateway_mcp_apps_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "list_tools", AsyncMock(return_value=([mock_tool, app_only_tool], None)))

    token = server_id_var.set(None)
    result = await list_tools()
    server_id_var.reset(token)

    payload = result[0].model_dump(by_alias=True, exclude_none=True)
    assert [tool.name for tool in result] == ["open_widget"]
    assert payload["_meta"]["ui"]["resourceUri"] == "ui://widgets/example"


@pytest.mark.asyncio
async def test_list_tools_apps_client_still_hides_app_only_helpers(monkeypatch):
    """Self-declared Apps capability must not expose app-only helpers via normal tools/list."""
    # Standard
    from unittest.mock import PropertyMock

    mock_db = MagicMock()
    model_tool = SimpleNamespace(
        name="mcp-apps-open-contact-form",
        original_name="open_contact_form",
        title="Open Contact Form",
        description="Open contact form",
        input_schema={"type": "object"},
        output_schema=None,
        annotations={},
        extension_metadata={MCP_UI_EXTENSION: {"resourceUri": "ui://apps/contact-form", "visibility": ["model"]}},
    )
    app_tool = SimpleNamespace(
        name="mcp-apps-submit-contact-form",
        original_name="submit_contact_form",
        title="Submit Contact Form",
        description="Submit contact form",
        input_schema={"type": "object"},
        output_schema=None,
        annotations={},
        extension_metadata={MCP_UI_EXTENSION: {"resourceUri": "ui://apps/contact-form", "visibility": ["app"]}},
    )

    client_params = SimpleNamespace(
        capabilities=SimpleNamespace(
            extensions={
                MCP_UI_EXTENSION: {
                    "mimeTypes": ["text/html;profile=mcp-app"],
                }
            }
        )
    )
    mock_ctx = SimpleNamespace(meta=None, session=SimpleNamespace(client_params=client_params))

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.services.mcp_apps.settings.mcpgateway_mcp_apps_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "list_tools", AsyncMock(return_value=([model_tool, app_tool], None)))

    with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
        token = server_id_var.set(None)
        try:
            result = await list_tools()
        finally:
            server_id_var.reset(token)

    assert [tool.name for tool in result] == ["mcp-apps-open-contact-form"]
    payload = result[0].model_dump(by_alias=True, exclude_none=True)
    assert payload["_meta"]["ui"]["visibility"] == ["model"]


@pytest.mark.asyncio
async def test_list_tools_normalizes_null_description(monkeypatch):
    """Test list_tools normalizes null tool descriptions for MCP clients."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_tools, server_id_var, tool_service

    mock_db = MagicMock()
    mock_tool = MagicMock()
    mock_tool.name = "t"
    mock_tool.description = None
    mock_tool.input_schema = {"type": "object"}
    mock_tool.output_schema = None
    mock_tool.annotations = {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "list_tools", AsyncMock(return_value=([mock_tool], None)))

    token = server_id_var.set(None)
    result = await list_tools()
    server_id_var.reset(token)

    assert isinstance(result, list)
    assert result[0].name == "t"
    assert result[0].description == ""


@pytest.mark.asyncio
async def test_list_tools_exception_no_server_id(monkeypatch, caplog):
    """Test list_tools returns [] and logs exception on error when no server_id."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_tools, server_id_var, tool_service

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "list_tools", AsyncMock(side_effect=Exception("fail!")))

    token = server_id_var.set(None)
    with caplog.at_level("ERROR"):
        result = await list_tools()
        assert result == []
        assert "Error listing tools:fail!" in caplog.text
    server_id_var.reset(token)


@pytest.mark.asyncio
async def test_list_tools_exception_with_server_id(monkeypatch, caplog):
    """Test list_tools returns [] and logs exception on error when server_id is set."""

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "list_server_tools", AsyncMock(side_effect=Exception("server fail!")))

    # Set authenticated user context to bypass OAuth enforcement
    user_token = user_context_var.set({"is_authenticated": True, "sub": "test@example.com"})
    server_token = server_id_var.set("test-server-id")

    with caplog.at_level("ERROR"):
        result = await list_tools()
        assert result == []
        assert "Error listing tools:server fail!" in caplog.text

    server_id_var.reset(server_token)
    user_context_var.reset(user_token)


# ---------------------------------------------------------------------------
# list_prompts tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_prompts_with_server_id(monkeypatch):
    """Test list_prompts returns prompts for a server_id."""
    # First-Party
    from mcpgateway.schemas import PromptArgument as SchemaPromptArgument

    mock_db = MagicMock()
    mock_prompt = MagicMock()
    mock_prompt.name = "prompt1"
    mock_prompt.title = "Prompt Title"
    mock_prompt.description = "test prompt"
    mock_prompt.arguments = [SchemaPromptArgument(name="arg1", description="desc1", required=False)]

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "list_server_prompts", AsyncMock(return_value=[mock_prompt]))

    # Set authenticated user context to bypass OAuth enforcement
    user_token = user_context_var.set({"is_authenticated": True, "sub": "test@example.com"})
    server_token = server_id_var.set("test-server")

    result = await list_prompts()
    server_id_var.reset(server_token)
    user_context_var.reset(user_token)

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].name == "prompt1"
    assert getattr(result[0], "title", None) == "Prompt Title"
    assert result[0].description == "test prompt"
    assert len(result[0].arguments) == 1
    assert isinstance(result[0].arguments[0], PromptArgument)
    assert result[0].arguments[0].name == "arg1"
    assert result[0].arguments[0].required is False


@pytest.mark.asyncio
async def test_list_prompts_no_server_id(monkeypatch):
    """Test list_prompts returns prompts when no server_id is set."""
    # First-Party
    from mcpgateway.schemas import PromptArgument as SchemaPromptArgument
    from mcpgateway.transports.streamablehttp_transport import list_prompts, prompt_service, server_id_var

    mock_db = MagicMock()
    mock_prompt = MagicMock()
    mock_prompt.name = "global_prompt"
    mock_prompt.title = "Global Prompt Title"
    mock_prompt.description = "global test prompt"
    mock_prompt.arguments = [SchemaPromptArgument(name="global_arg", description="desc", required=True)]

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "list_prompts", AsyncMock(return_value=([mock_prompt], None)))

    token = server_id_var.set(None)
    result = await list_prompts()
    server_id_var.reset(token)

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].name == "global_prompt"
    assert getattr(result[0], "title", None) == "Global Prompt Title"
    assert result[0].description == "global test prompt"
    assert len(result[0].arguments) == 1
    assert isinstance(result[0].arguments[0], PromptArgument)
    assert result[0].arguments[0].name == "global_arg"


@pytest.mark.asyncio
async def test_list_prompts_exception_with_server_id(monkeypatch, caplog):
    """Test list_prompts returns [] and logs exception when server_id is set."""

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "list_server_prompts", AsyncMock(side_effect=Exception("server prompt fail!")))

    # Set authenticated user context to bypass OAuth enforcement
    user_token = user_context_var.set({"is_authenticated": True, "sub": "test@example.com"})
    server_token = server_id_var.set("test-server")

    with caplog.at_level("ERROR"):
        result = await list_prompts()
        assert result == []
        assert "Error listing Prompts:server prompt fail!" in caplog.text

    server_id_var.reset(server_token)
    user_context_var.reset(user_token)


@pytest.mark.asyncio
async def test_list_prompts_exception_no_server_id(monkeypatch, caplog):
    """Test list_prompts returns [] and logs exception when no server_id."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_prompts, prompt_service, server_id_var

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "list_prompts", AsyncMock(side_effect=Exception("global prompt fail!")))

    token = server_id_var.set(None)
    with caplog.at_level("ERROR"):
        result = await list_prompts()
        assert result == []
        assert "Error listing prompts:global prompt fail!" in caplog.text
    server_id_var.reset(token)


# ---------------------------------------------------------------------------
# get_prompt tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_prompt_success(monkeypatch):
    """Test get_prompt returns prompt result on success."""
    # Third-Party
    from mcp_types import PromptMessage, TextContent

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt, prompt_service, types

    mock_db = MagicMock()
    # Create proper PromptMessage structure
    mock_message = PromptMessage(role="user", content=TextContent(type="text", text="test message"))
    mock_result = MagicMock()
    mock_result.messages = [mock_message]
    mock_result.description = "test prompt description"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "get_prompt", AsyncMock(return_value=mock_result))

    result = await get_prompt("test_prompt", {"arg1": "value1"})

    assert isinstance(result, types.GetPromptResult)
    assert len(result.messages) == 1
    assert result.description == "test prompt description"


@pytest.mark.asyncio
async def test_get_prompt_no_content(monkeypatch, caplog):
    """Test get_prompt returns [] and logs warning if no content."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt, prompt_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_result.messages = []

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "get_prompt", AsyncMock(return_value=mock_result))

    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        result = await get_prompt("empty_prompt")
        assert isinstance(result, types.GetPromptResult)
        assert result.messages == []
        assert "No content returned by prompt: empty_prompt" in caplog.text


@pytest.mark.asyncio
async def test_get_prompt_no_result(monkeypatch, caplog):
    """Test get_prompt returns [] and logs warning if no result."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt, prompt_service

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "get_prompt", AsyncMock(return_value=None))

    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        result = await get_prompt("missing_prompt")
        assert isinstance(result, types.GetPromptResult)
        assert result.messages == []
        assert "No content returned by prompt: missing_prompt" in caplog.text


@pytest.mark.asyncio
async def test_get_prompt_service_exception(monkeypatch, caplog):
    """Service exceptions from get_prompt are logged and re-raised (not swallowed as [])."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt, prompt_service

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "get_prompt", AsyncMock(side_effect=Exception("service error!")))

    with caplog.at_level("ERROR"):
        with pytest.raises(Exception, match="service error!"):
            await get_prompt("error_prompt")
        assert "Error getting prompt 'error_prompt': service error!" in caplog.text


@pytest.mark.asyncio
async def test_get_prompt_outer_exception(monkeypatch, caplog):
    """Outer-scope exceptions from get_prompt are logged and re-raised."""
    # Standard
    from contextlib import asynccontextmanager

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt

    # Cause an exception during get_db context management
    @asynccontextmanager
    async def failing_get_db():
        raise Exception("db error!")
        yield  # pragma: no cover

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", failing_get_db)

    with caplog.at_level("ERROR"):
        with pytest.raises(Exception, match="db error!"):
            await get_prompt("db_error_prompt")
        assert "Error getting prompt 'db_error_prompt': db error!" in caplog.text


# ---------------------------------------------------------------------------
# list_resources tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_resources_with_server_id(monkeypatch):
    """Test list_resources returns resources for a server_id."""

    mock_db = MagicMock()
    mock_resource = MagicMock()
    mock_resource.uri = "file:///test.txt"
    mock_resource.name = "test resource"
    mock_resource.title = "Resource Title"
    mock_resource.description = "test description"
    mock_resource.mime_type = "text/plain"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "list_server_resources", AsyncMock(return_value=[mock_resource]))

    # Set authenticated user context to bypass OAuth enforcement
    user_token = user_context_var.set({"is_authenticated": True, "sub": "test@example.com"})
    server_token = server_id_var.set("test-server")

    result = await list_resources()

    server_id_var.reset(server_token)
    user_context_var.reset(user_token)

    assert isinstance(result, list)
    assert len(result) == 1
    assert str(result[0].uri) == "file:///test.txt"
    assert result[0].name == "test resource"
    assert getattr(result[0], "title", None) == "Resource Title"
    assert result[0].description == "test description"


@pytest.mark.asyncio
async def test_list_resources_no_server_id(monkeypatch):
    """Test list_resources returns resources when no server_id is set."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resources, resource_service, server_id_var

    mock_db = MagicMock()
    mock_resource = MagicMock()
    mock_resource.uri = "http://example.com/resource"
    mock_resource.name = "global resource"
    mock_resource.title = "Global Resource Title"
    mock_resource.description = "global description"
    mock_resource.mime_type = "application/json"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "list_resources", AsyncMock(return_value=([mock_resource], None)))

    token = server_id_var.set(None)
    result = await list_resources()
    server_id_var.reset(token)

    assert isinstance(result, list)
    assert len(result) == 1
    assert str(result[0].uri) == "http://example.com/resource"
    assert getattr(result[0], "title", None) == "Global Resource Title"
    assert result[0].name == "global resource"


@pytest.mark.asyncio
async def test_list_resources_exception_with_server_id(monkeypatch, caplog):
    """Test list_resources returns [] and logs exception when server_id is set."""

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "list_server_resources", AsyncMock(side_effect=Exception("server resource fail!")))

    # Set authenticated user context to bypass OAuth enforcement
    user_token = user_context_var.set({"is_authenticated": True, "sub": "test@example.com"})
    server_token = server_id_var.set("test-server")

    with caplog.at_level("ERROR"):
        result = await list_resources()
        assert result == []
        assert "Error listing Resources:server resource fail!" in caplog.text

    server_id_var.reset(server_token)
    user_context_var.reset(user_token)


@pytest.mark.asyncio
async def test_list_resources_exception_no_server_id(monkeypatch, caplog):
    """Test list_resources returns [] and logs exception when no server_id."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resources, resource_service, server_id_var

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "list_resources", AsyncMock(side_effect=Exception("global resource fail!")))

    token = server_id_var.set(None)
    with caplog.at_level("ERROR"):
        result = await list_resources()
        assert result == []
        assert "Error listing resources:global resource fail!" in caplog.text
    server_id_var.reset(token)


# ---------------------------------------------------------------------------
# list_resource_templates tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_resource_templates_public_only_token(monkeypatch):
    """Test list_resource_templates passes empty token_teams for public-only access."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resource_templates, resource_service, server_id_var, user_context_var

    mock_db = MagicMock()
    mock_template = MagicMock()
    mock_template.model_dump = MagicMock(return_value={"uri_template": "file:///{path}", "name": "Files"})

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    # Track what parameters were passed to the service
    captured_calls = []

    async def mock_list_templates(db, user_email=None, token_teams=None, server_id=None):
        captured_calls.append({"user_email": user_email, "token_teams": token_teams, "server_id": server_id})
        return [mock_template]

    monkeypatch.setattr(resource_service, "list_resource_templates", mock_list_templates)

    # Set public-only user context (no auth, teams=None which becomes [])
    user_token = user_context_var.set({"email": None, "teams": None, "is_admin": False, "is_authenticated": True})
    server_token = server_id_var.set("test-server")
    try:
        result = await list_resource_templates()
    finally:
        user_context_var.reset(user_token)
        server_id_var.reset(server_token)

    # Verify the service was called with public-only access (empty teams)
    assert len(captured_calls) == 1
    assert captured_calls[0]["user_email"] is None
    assert captured_calls[0]["token_teams"] == []  # Public-only (secure default)
    assert captured_calls[0]["server_id"] == "test-server"

    assert isinstance(result, list)
    assert len(result) == 1


@pytest.mark.asyncio
async def test_list_resource_templates_admin_unrestricted(monkeypatch):
    """Test list_resource_templates passes token_teams=None for admin users without team restrictions."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resource_templates, resource_service, server_id_var, user_context_var

    mock_db = MagicMock()
    mock_template = MagicMock()
    mock_template.model_dump = MagicMock(return_value={"uri_template": "file:///{path}", "name": "Files"})

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    captured_calls = []

    async def mock_list_templates(db, user_email=None, token_teams=None, server_id=None):
        captured_calls.append({"user_email": user_email, "token_teams": token_teams, "server_id": server_id})
        return [mock_template]

    monkeypatch.setattr(resource_service, "list_resource_templates", mock_list_templates)

    # Set admin user context with no team restrictions
    user_token = user_context_var.set({"email": "admin@example.com", "teams": None, "is_admin": True, "is_authenticated": True})
    server_token = server_id_var.set("test-server")
    try:
        result = await list_resource_templates()
    finally:
        user_context_var.reset(user_token)
        server_id_var.reset(server_token)

    # Verify the service was called with admin unrestricted access
    assert len(captured_calls) == 1
    assert captured_calls[0]["user_email"] == "admin@example.com"  # Admin bypass preserves email
    assert captured_calls[0]["token_teams"] is None  # Unrestricted
    assert captured_calls[0]["server_id"] == "test-server"

    assert isinstance(result, list)
    assert len(result) == 1


@pytest.mark.asyncio
async def test_list_resource_templates_team_scoped(monkeypatch):
    """Test list_resource_templates passes token_teams for team-scoped access."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resource_templates, resource_service, server_id_var, user_context_var

    mock_db = MagicMock()
    mock_template = MagicMock()
    mock_template.model_dump = MagicMock(return_value={"uri_template": "file:///{path}", "name": "Files"})

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    captured_calls = []

    async def mock_list_templates(db, user_email=None, token_teams=None, server_id=None):
        captured_calls.append({"user_email": user_email, "token_teams": token_teams, "server_id": server_id})
        return [mock_template]

    monkeypatch.setattr(resource_service, "list_resource_templates", mock_list_templates)

    # Set user context with specific team membership
    user_token = user_context_var.set({"email": "user@example.com", "teams": ["team-1", "team-2"], "is_admin": False, "is_authenticated": True})
    server_token = server_id_var.set("test-server")
    try:
        result = await list_resource_templates()
    finally:
        user_context_var.reset(user_token)
        server_id_var.reset(server_token)

    # Verify the service was called with team-scoped access
    assert len(captured_calls) == 1
    assert captured_calls[0]["user_email"] == "user@example.com"
    assert captured_calls[0]["token_teams"] == ["team-1", "team-2"]
    assert captured_calls[0]["server_id"] == "test-server"

    assert isinstance(result, list)
    assert len(result) == 1


# ---------------------------------------------------------------------------
# read_resource tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_resource_success(monkeypatch):
    """Test read_resource returns resource content on success."""
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import read_resource, resource_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_result.text = "resource content here"
    mock_result.blob = None  # Explicitly set to None so text is returned
    mock_result.mime_type = "text/html;profile=mcp-app"
    mock_result.meta = {"ui": {"prefersBorder": True}}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "read_resource", AsyncMock(return_value=mock_result))

    test_uri = AnyUrl("file:///test.txt")
    result = await read_resource(test_uri)

    assert _read_content(result) == "resource content here"


@pytest.mark.asyncio
async def test_read_resource_no_content(monkeypatch, caplog):
    """Test read_resource returns empty string and logs warning if no content."""
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import read_resource, resource_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_result.text = ""
    mock_result.blob = None

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "read_resource", AsyncMock(return_value=mock_result))

    test_uri = AnyUrl("file:///empty.txt")
    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        result = await read_resource(test_uri)
        assert result == ""
        assert "No content returned by resource: file:///empty.txt" in caplog.text


@pytest.mark.asyncio
async def test_read_resource_no_result(monkeypatch, caplog):
    """Test read_resource returns empty string and logs warning if no result."""
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import read_resource, resource_service

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "read_resource", AsyncMock(return_value=None))

    test_uri = AnyUrl("file:///missing.txt")
    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        result = await read_resource(test_uri)
        assert result == ""
        assert "No content returned by resource: file:///missing.txt" in caplog.text


@pytest.mark.asyncio
async def test_read_resource_service_exception(monkeypatch, caplog):
    """Service exceptions from read_resource are logged and re-raised (not masked as \"\")."""
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import read_resource, resource_service

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "read_resource", AsyncMock(side_effect=Exception("service error!")))

    test_uri = AnyUrl("file:///error.txt")
    with caplog.at_level("ERROR"):
        with pytest.raises(Exception, match="service error!"):
            await read_resource(test_uri)
        assert "Error reading resource 'file:///error.txt': service error!" in caplog.text


@pytest.mark.asyncio
async def test_read_resource_service_resource_error_propagates(monkeypatch):
    """Resource service failures propagate as MCP-level resource errors."""
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.services.resource_service import ResourceError
    from mcpgateway.transports.streamablehttp_transport import read_resource, resource_service

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "read_resource", AsyncMock(side_effect=ResourceError("template did not resolve")))

    test_uri = AnyUrl("file:///template.txt")
    with pytest.raises(ResourceError, match="template did not resolve"):
        await read_resource(test_uri)


@pytest.mark.asyncio
async def test_read_resource_outer_exception(monkeypatch, caplog):
    """Outer-scope exceptions from read_resource are logged and re-raised."""
    # Standard
    from contextlib import asynccontextmanager

    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import read_resource

    # Cause an exception during get_db context management
    @asynccontextmanager
    async def failing_get_db():
        raise Exception("db error!")
        yield  # pragma: no cover

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", failing_get_db)

    test_uri = AnyUrl("file:///db_error.txt")
    with caplog.at_level("ERROR"):
        with pytest.raises(Exception, match="db error!"):
            await read_resource(test_uri)
        assert "Error reading resource 'file:///db_error.txt': db error!" in caplog.text


# ---------------------------------------------------------------------------
# streamable_http_auth tests
# ---------------------------------------------------------------------------


# def _make_scope(path: str, headers: list[tuple[bytes, bytes]] | None = None) -> Scope:  # helper
#     return {
#         "type": "http",
#         "path": path,
#         "headers": headers or [],
#     }


def _make_scope(path: str, headers: list[tuple[bytes, bytes]] | None = None, method: str = "POST", client: tuple[str, int] | None = ("127.0.0.1", 0)) -> Scope:
    scope: dict = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
        "modified_path": path,
        "scheme": "https",
        "server": ("localhost", 4444),
    }
    if client is not None:
        scope["client"] = client
    return scope


@pytest.mark.asyncio
async def test_auth_all_ok(monkeypatch):
    """Valid Bearer token passes; function returns True and does *not* send."""

    async def fake_verify(token):  # noqa: D401 - stub
        assert token == "good-token"
        return {"ok": True}

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    messages = []

    async def send(msg):  # collect ASGI messages for later inspection
        messages.append(msg)

    scope = _make_scope(
        "/servers/1/mcp",
        headers=[(b"authorization", b"Bearer good-token")],
    )

    assert await streamable_http_auth(scope, None, send) is True
    assert messages == []  # nothing sent - auth succeeded


@pytest.mark.asyncio
async def test_auth_failure(monkeypatch):
    """When verify_credentials raises and mcp_require_auth=True, auth func responds 401 and returns False."""

    async def fake_verify(_):  # noqa: D401 - stub that always fails
        raise HTTPException(status_code=401, detail="bad token")

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)
    # Enable strict auth mode to test 401 behavior
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)

    sent = []

    async def send(msg):
        sent.append(msg)

    scope = _make_scope(
        "/servers/1/mcp",
        headers=[(b"authorization", b"Bearer bad")],
    )

    result = await streamable_http_auth(scope, None, send)

    # First ASGI message should be http.response.start with 401
    assert result is False
    assert sent and sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == tr.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_streamable_http_auth_skips_non_mcp():
    """Auth returns True for non-/mcp paths."""
    scope = _make_scope("/notmcp")
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is True
    assert called == []


@pytest.mark.asyncio
async def test_streamable_http_auth_skips_well_known_rfc9728_even_when_strict(monkeypatch):
    """RFC 9728 well-known metadata paths should bypass MCP auth gate."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    scope = _make_scope("/.well-known/oauth-protected-resource/servers/550e8400-e29b-41d4-a716-446655440000/mcp")
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is True
    assert called == []


@pytest.mark.asyncio
async def test_streamable_http_auth_requires_auth_for_mcp_sse(monkeypatch):
    """Auth should require authentication for /mcp/sse paths."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    scope = _make_scope("/mcp/sse")
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False
    assert len(called) == 2  # http.response.start + http.response.body
    assert called[0]["type"] == "http.response.start"
    assert called[0]["status"] == 401
    assert called[1]["type"] == "http.response.body"
    assert b"Authentication required" in called[1]["body"]


@pytest.mark.asyncio
async def test_streamable_http_auth_requires_auth_for_mcp_message(monkeypatch):
    """Auth should require authentication for /mcp/message paths."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    scope = _make_scope("/mcp/message")
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False
    assert len(called) == 2  # http.response.start + http.response.body
    assert called[0]["type"] == "http.response.start"
    assert called[0]["status"] == 401
    assert called[1]["type"] == "http.response.body"
    assert b"Authentication required" in called[1]["body"]


@pytest.mark.asyncio
async def test_streamable_http_auth_requires_auth_for_servers_mcp_sse(monkeypatch):
    """Auth should require authentication for /servers/{id}/mcp/sse paths."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", AsyncMock(return_value=None))
    scope = _make_scope("/servers/test-server-id/mcp/sse")
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False
    assert len(called) == 2  # http.response.start + http.response.body
    assert called[0]["type"] == "http.response.start"
    assert called[0]["status"] == 401
    assert called[1]["type"] == "http.response.body"
    assert b"Authentication required" in called[1]["body"]


@pytest.mark.asyncio
async def test_streamable_http_auth_requires_auth_for_servers_mcp_message(monkeypatch):
    """Auth should require authentication for /servers/{id}/mcp/message paths."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", AsyncMock(return_value=None))
    scope = _make_scope("/servers/test-server-id/mcp/message")
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False
    assert len(called) == 2  # http.response.start + http.response.body
    assert called[0]["type"] == "http.response.start"
    assert called[0]["status"] == 401
    assert called[1]["type"] == "http.response.body"
    assert b"Authentication required" in called[1]["body"]


@pytest.mark.asyncio
async def test_streamable_http_auth_allows_mcp_sse_with_valid_token(monkeypatch):
    """Auth should allow /mcp/sse with valid Bearer token."""
    # Standard
    from unittest.mock import patch

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", False)

    async def fake_verify(token):
        return {"sub": "admin@example.com", "teams": None, "is_admin": True}

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/mcp/sse", headers=[(b"authorization", b"Bearer valid-token")])
    called = []

    async def send(msg):
        called.append(msg)

    with (
        patch("mcpgateway.cache.auth_cache.get_auth_cache", return_value=None),
        patch("mcpgateway.auth._get_user_by_email_sync", return_value=None),
        patch("mcpgateway.auth._check_token_revoked_sync", return_value=False),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is True
    assert called == []


@pytest.mark.asyncio
async def test_streamable_http_auth_allows_mcp_message_with_valid_token(monkeypatch):
    """Auth should allow /mcp/message with valid Bearer token."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", False)

    async def fake_verify(token):
        return {"sub": "admin@example.com", "teams": None, "is_admin": True}

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/mcp/message", headers=[(b"authorization", b"Bearer valid-token")])
    called = []

    async def send(msg):
        called.append(msg)

    with (
        patch("mcpgateway.cache.auth_cache.get_auth_cache", return_value=None),
        patch("mcpgateway.auth._get_user_by_email_sync", return_value=None),
        patch("mcpgateway.auth._check_token_revoked_sync", return_value=False),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is True
    assert called == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/sse/", "/mcp/message/", "/servers/test-id/mcp/sse/", "/servers/test-id/mcp/message/"])
async def test_streamable_http_auth_requires_auth_for_trailing_slash_variants(monkeypatch, path):
    """Auth must not be bypassed by appending a trailing slash to MCP transport paths."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", AsyncMock(return_value=None))
    scope = _make_scope(path)
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False, f"Path {path} should require auth but was allowed through"
    assert called[0]["status"] == 401


@pytest.mark.asyncio
async def test_streamable_http_auth_skips_cors_preflight():
    """Auth returns True for CORS preflight requests (OPTIONS with Origin and Access-Control-Request-Method)."""
    # CORS preflight requests cannot carry Authorization headers, so they must be exempt from auth
    # A proper preflight has: OPTIONS method + Origin header + Access-Control-Request-Method header
    # See: https://developer.mozilla.org/en-US/docs/Web/HTTP/CORS#preflighted_requests
    scope = _make_scope(
        "/servers/1/mcp",
        method="OPTIONS",
        headers=[
            (b"origin", b"http://localhost:3000"),
            (b"access-control-request-method", b"POST"),
        ],
    )
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is True
    assert called == []  # No response sent - auth skipped entirely


@pytest.mark.asyncio
async def test_streamable_http_auth_requires_auth_for_options_without_cors_headers(monkeypatch):
    """OPTIONS without CORS preflight headers still requires auth (not a true preflight)."""
    # Enable strict auth mode to verify non-preflight OPTIONS still goes through normal auth
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    # Stub per-server OAuth check — this test validates OPTIONS handling, not OAuth
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", AsyncMock(return_value=None))

    # OPTIONS request without Origin or Access-Control-Request-Method is NOT a CORS preflight
    scope = _make_scope("/servers/1/mcp", method="OPTIONS")
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    # Should fail auth since no Authorization header and it's not a CORS preflight
    assert result is False
    assert called and called[0]["type"] == "http.response.start"
    assert called[0]["status"] == tr.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_streamable_http_auth_no_authorization_strict_mode(monkeypatch):
    """Auth returns False and sends 401 if no Authorization header when mcp_require_auth=True."""
    # Enable strict auth mode to test 401 behavior
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    # Stub per-server OAuth check — this test validates strict-mode 401, not per-server OAuth
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", AsyncMock(return_value=None))

    scope = _make_scope("/servers/1/mcp")
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False
    assert called and called[0]["type"] == "http.response.start"
    assert called[0]["status"] == tr.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_streamable_http_auth_no_authorization_permissive_mode(monkeypatch):
    """Auth allows unauthenticated requests with public-only access when mcp_require_auth=False."""
    # Ensure permissive mode (default)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)
    # Stub out per-server OAuth check — this test validates permissive-mode plumbing, not OAuth
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", AsyncMock(return_value=None))

    scope = _make_scope("/servers/1/mcp")
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is True  # Allowed through
    assert called == []  # No 401 sent

    # Verify user context was set with public-only access
    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("email") is None
    assert user_ctx.get("teams") == []  # Public-only
    assert user_ctx.get("is_authenticated") is False


# --- Auth bypass regression tests for /mcp/{server_id} (Fixes #3752, #3812) ---


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/abc123def", "/mcp/test", "/mcp/../admin", "/mcp/nonexistent-id"])
async def test_streamable_http_auth_rejects_undocumented_mcp_subpaths(monkeypatch, path):
    """Regression: undocumented /mcp/* sub-paths are rejected with 404.

    Before fix, the auth gate only matched paths ending with /mcp. Since
    /mcp/{server_id} ends with the server ID (not /mcp), authenticate()
    returned True immediately — skipping ALL auth and serving tools via an
    undocumented global alias.  Now these paths are rejected as 404 regardless
    of auth mode, since /mcp/{id} is not a valid endpoint.  (Fixes #3812)
    """
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)

    scope = _make_scope(path)
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False
    assert called and called[0]["type"] == "http.response.start"
    assert called[0]["status"] == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/abc123def", "/mcp/test"])
async def test_streamable_http_auth_rejects_undocumented_mcp_subpaths_permissive(monkeypatch, path):
    """Undocumented /mcp/* sub-paths rejected even in permissive mode (not an auth bypass)."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    scope = _make_scope(path)
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False
    assert called[0]["status"] == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/mcp/../admin",  # Uvicorn decodes %2e%2e → .. before scope["path"]
        "/mcp/./hidden",  # single-dot segment
        "/mcp//message",  # double-slash (NOT the same as /mcp/message)
        "/mcp/ ",  # trailing space
    ],
)
async def test_streamable_http_auth_rejects_decoded_path_traversal_variants(monkeypatch, path):
    """Defense-in-depth: percent-decoded path variants must still be rejected.

    Uvicorn percent-decodes scope["path"] before our code runs (e.g.
    /mcp/%2e%2e/admin becomes /mcp/../admin).  These tests verify the
    allowlist check is not bypassed by decoded traversal sequences.
    """
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)

    scope = _make_scope(path)
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False
    assert called and called[0]["status"] == 404


@pytest.mark.asyncio
async def test_streamable_http_auth_oauth_server_returns_resource_metadata_in_strict_mode(monkeypatch):
    """Per-server OAuth runs before global strict-mode check so resource_metadata is included.

    Before fix, strict mode (mcp_require_auth=True) returned a generic
    WWW-Authenticate: Bearer without resource_metadata URL, preventing
    MCP clients from discovering the OAuth server.  (Fixes #3752)
    """
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)

    mock_server = MagicMock()
    mock_server.oauth_enabled = True

    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

    scope = _make_scope("/servers/abc123def/mcp")
    called = []

    async def send(msg):
        called.append(msg)

    token = tr._oauth_checked_var.set(False)
    try:
        result = await streamable_http_auth(scope, None, send)
    finally:
        tr._oauth_checked_var.reset(token)
    assert result is False
    assert called[0]["status"] == 401
    # Key assertion: resource_metadata URL must be present even in strict mode
    www_auth = dict(called[0].get("headers", [])).get(b"www-authenticate", b"").decode()
    assert "resource_metadata=" in www_auth


@pytest.mark.asyncio
async def test_streamable_http_auth_wrong_scheme(monkeypatch):
    """Auth returns False and sends 401 if Authorization is not Bearer and mcp_require_auth=True."""

    async def fake_verify(token):
        raise AssertionError("Should not be called")

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)
    # Enable strict auth mode to test 401 behavior
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    # Stub per-server OAuth check — this test validates scheme rejection, not OAuth
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", AsyncMock(return_value=None))
    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Basic foobar")])
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False
    assert called and called[0]["type"] == "http.response.start"
    assert called[0]["status"] == tr.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_streamable_http_auth_bearer_no_token(monkeypatch):
    """Auth returns False and sends 401 if Bearer but no token and mcp_require_auth=True."""

    async def fake_verify(token):
        raise AssertionError("Should not be called")

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)
    # Enable strict auth mode to test 401 behavior
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)
    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer")])
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False
    assert called and called[0]["type"] == "http.response.start"
    assert called[0]["status"] == tr.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_streamable_http_auth_bearer_no_token_permissive_mode(monkeypatch):
    """Bearer-without-token should still return 401 when mcp_require_auth=False."""

    async def fake_verify(token):
        raise AssertionError("Should not be called")

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)
    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer")])
    called = []

    async def send(msg):
        called.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is False
    assert called and called[0]["type"] == "http.response.start"
    assert called[0]["status"] == tr.HTTP_401_UNAUTHORIZED


# ---------------------------------------------------------------------------
# Session Manager tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_manager_wrapper_initialization(monkeypatch):
    """Test SessionManagerWrapper initialize and shutdown."""
    # Standard
    from contextlib import asynccontextmanager

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def handle_request(self, scope, receive, send):
            self.called = True

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    await wrapper.shutdown()


@pytest.mark.asyncio
async def test_session_manager_wrapper_initialization_stateful(monkeypatch):
    """Test SessionManagerWrapper initialization with stateful sessions enabled."""
    # Standard
    from contextlib import asynccontextmanager

    class DummySessionManager:
        def __init__(self, **kwargs):
            self.config = kwargs

        @asynccontextmanager
        async def run(self):
            yield self

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def handle_request(self, scope, receive, send):
            self.called = True

    captured_config = {}

    def capture_manager(**kwargs):
        captured_config.update(kwargs)
        return DummySessionManager(**kwargs)

    # Mock settings to enable stateful sessions with InMemoryEventStore
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.json_response_enabled", False)
    # Ensure InMemoryEventStore is used (not Redis) by clearing Redis settings
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.redis_url", "")
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", capture_manager)

    wrapper = SessionManagerWrapper()

    # Verify that stateful configuration was used
    assert captured_config["stateless"] is False
    assert captured_config["event_store"] is not None
    assert isinstance(captured_config["event_store"], tr.InMemoryEventStore)

    await wrapper.initialize()
    await wrapper.shutdown()


@pytest.mark.asyncio
async def test_session_manager_wrapper_handle_streamable_http(monkeypatch):
    """Test handle_streamable_http sets server_id and calls handle_request."""
    # Standard
    from contextlib import asynccontextmanager

    async def send(msg):
        sent.append(msg)

    class DummySessionManager:
        def __init__(self):
            self._server_instances = {}  # Add _server_instances attribute

        @asynccontextmanager
        async def run(self):
            yield self

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def handle_request(self, scope, receive, send_func):
            self.called = True
            # Send proper ASGI messages
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    scope = _make_scope("/servers/123/mcp")
    sent = []
    await wrapper.handle_streamable_http(scope, None, send)
    await wrapper.shutdown()
    # Verify proper ASGI messages were sent
    assert len(sent) == 2
    assert sent[0]["type"] == "http.response.start"
    assert sent[1]["type"] == "http.response.body"


@pytest.mark.asyncio
async def test_session_manager_wrapper_handle_streamable_http_no_server_id(monkeypatch):
    """Test handle_streamable_http without server_id match in path."""
    # Standard
    from contextlib import asynccontextmanager

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import server_id_var

    async def send(msg):
        sent.append(msg)

    class DummySessionManager:
        def __init__(self):
            self._server_instances = {}  # Add _server_instances attribute

        @asynccontextmanager
        async def run(self):
            yield self

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def handle_request(self, scope, receive, send_func):
            self.called = True
            # Check that server_id was set to None
            assert server_id_var.get() is None
            # Send proper ASGI messages
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"ok_no_server"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    # Use a path that doesn't match the server_id pattern
    scope = _make_scope("/some/other/path")
    sent = []
    await wrapper.handle_streamable_http(scope, None, send)
    await wrapper.shutdown()
    # Verify proper ASGI messages were sent
    assert len(sent) == 2
    assert sent[0]["type"] == "http.response.start"
    assert sent[1]["type"] == "http.response.body"


@pytest.mark.asyncio
async def test_session_manager_wrapper_handle_streamable_http_exception(monkeypatch, caplog):
    """Test handle_streamable_http returns 503 when server validation fails."""
    # Standard
    from contextlib import asynccontextmanager

    class DummySessionManager:
        def __init__(self):
            self._server_instances = {}  # Add _server_instances attribute

        @asynccontextmanager
        async def run(self):
            yield self

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def handle_request(self, scope, receive, send):
            self.called = True
            raise RuntimeError("fail")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    scope = _make_scope("/servers/123/mcp")

    # Track what was sent
    sent_messages = []

    async def send(msg):
        sent_messages.append(msg)

    # The new validation will catch the database error and return 503
    # before the RuntimeError from handle_request is reached
    await wrapper.handle_streamable_http(scope, None, send)
    await wrapper.shutdown()

    # Verify 503 response was sent due to server validation failure
    assert len(sent_messages) >= 2
    assert sent_messages[0]["type"] == "http.response.start"
    assert sent_messages[0]["status"] == 503
    assert "Failed to validate server ID" in caplog.text


# ---------------------------------------------------------------------------
# Ring buffer and per-stream sequence tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_store_sequence_per_stream():
    """Per-stream sequence numbers should be independent across streams."""
    store = InMemoryEventStore(max_events_per_stream=10)
    eid1 = await store.store_event("s1", {"id": 1})  # seq 0 for s1
    eid2 = await store.store_event("s2", {"id": 2})  # seq 0 for s2
    eid3 = await store.store_event("s1", {"id": 3})  # seq 1 for s1

    assert store.event_index[eid1].seq_num == 0
    assert store.event_index[eid2].seq_num == 0  # Different stream, same seq
    assert store.event_index[eid3].seq_num == 1


@pytest.mark.asyncio
async def test_event_store_replay_wraps_ring():
    """Replay should work correctly after ring buffer wrap-around."""
    store = InMemoryEventStore(max_events_per_stream=3)
    stream_id = "wrap"
    # Store 5 events; first 2 will be evicted
    ids = [await store.store_event(stream_id, {"id": i}) for i in range(5)]
    sent: List[tr.EventMessage] = []

    async def collector(msg):
        sent.append(msg)

    # Replay after event at index 2 (id=2), should get events 3 and 4
    await store.replay_events_after(ids[2], collector)
    assert [msg.message["id"] for msg in sent] == [3, 4]


@pytest.mark.asyncio
async def test_event_store_interleaved_streams():
    """Interleaved storage across streams should not affect replay correctness."""
    store = InMemoryEventStore(max_events_per_stream=5)
    # Interleave events across two streams
    s1_ids = []
    s2_ids = []
    for i in range(4):
        s1_ids.append(await store.store_event("s1", {"stream": "s1", "idx": i}))
        s2_ids.append(await store.store_event("s2", {"stream": "s2", "idx": i}))

    # Replay s1 from event 1 (should get events 2, 3)
    s1_sent: List[tr.EventMessage] = []

    async def s1_collector(msg):
        s1_sent.append(msg)

    result = await store.replay_events_after(s1_ids[1], s1_collector)
    assert result == "s1"
    assert len(s1_sent) == 2
    assert [m.message["idx"] for m in s1_sent] == [2, 3]

    # Replay s2 from event 0 (should get events 1, 2, 3)
    s2_sent: List[tr.EventMessage] = []

    async def s2_collector(msg):
        s2_sent.append(msg)

    result = await store.replay_events_after(s2_ids[0], s2_collector)
    assert result == "s2"
    assert len(s2_sent) == 3
    assert [m.message["idx"] for m in s2_sent] == [1, 2, 3]


@pytest.mark.asyncio
async def test_event_store_evicted_event_returns_none():
    """Replaying from an evicted event should return None."""
    store = InMemoryEventStore(max_events_per_stream=2)
    eid1 = await store.store_event("s", {"id": 1})
    await store.store_event("s", {"id": 2})
    await store.store_event("s", {"id": 3})  # Evicts eid1

    sent: List[tr.EventMessage] = []

    async def collector(msg):
        sent.append(msg)

    # eid1 is no longer in event_index
    result = await store.replay_events_after(eid1, collector)
    assert result is None
    assert sent == []


@pytest.mark.asyncio
async def test_event_store_last_event_in_stream():
    """Replaying from the last event should return stream_id with no events."""
    store = InMemoryEventStore(max_events_per_stream=10)
    await store.store_event("s", {"id": 1})
    eid2 = await store.store_event("s", {"id": 2})

    sent: List[tr.EventMessage] = []

    async def collector(msg):
        sent.append(msg)

    result = await store.replay_events_after(eid2, collector)
    assert result == "s"
    assert sent == []  # No events after the last one


@pytest.mark.asyncio
async def test_stream_buffer_len():
    """StreamBuffer.__len__ should return the count of events."""
    buffer = tr.StreamBuffer(entries=[None, None, None])
    assert len(buffer) == 0
    buffer.count = 2
    assert len(buffer) == 2


# ---------------------------------------------------------------------------
# Token Teams Context Tests (Issue #1915)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_auth_sets_user_context_with_teams(monkeypatch):
    """Auth sets user context with email, teams, and is_admin from JWT payload."""
    # Standard
    from unittest.mock import MagicMock, patch

    async def fake_verify(token):
        return {
            "sub": "user@example.com",
            "teams": ["team_a", "team_b"],
            "user": {"is_admin": True},
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    # Mock auth_cache to return valid membership (skip DB lookup)
    mock_auth_cache = MagicMock()
    mock_auth_cache.get_team_membership_valid_sync.return_value = True

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer good-token")])
    messages = []

    async def send(msg):
        messages.append(msg)

    with patch("mcpgateway.cache.auth_cache.get_auth_cache", return_value=mock_auth_cache):
        result = await streamable_http_auth(scope, None, send)

    assert result is True
    assert len(messages) == 0  # Should not send 401

    # Verify user context was set correctly
    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("email") == "user@example.com"
    assert user_ctx.get("teams") == ["team_a", "team_b"]
    assert user_ctx.get("is_admin") is True
    assert user_ctx.get("is_authenticated") is True


@pytest.mark.asyncio
async def test_streamable_http_auth_normalizes_dict_teams(monkeypatch):
    """Auth normalizes team dicts to string IDs."""
    # Standard
    from unittest.mock import MagicMock, patch

    async def fake_verify(token):
        return {
            "sub": "user@example.com",
            "teams": [{"id": "t1", "name": "Team 1"}, {"id": "t2", "name": "Team 2"}],
            "user": {"is_admin": False},
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    # Mock auth_cache to return valid membership (skip DB lookup)
    mock_auth_cache = MagicMock()
    mock_auth_cache.get_team_membership_valid_sync.return_value = True

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer good-token")])

    async def send(msg):
        pass

    with patch("mcpgateway.cache.auth_cache.get_auth_cache", return_value=mock_auth_cache):
        result = await streamable_http_auth(scope, None, send)

    assert result is True

    # Verify teams were normalized to IDs
    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("teams") == ["t1", "t2"]


@pytest.mark.asyncio
async def test_streamable_http_auth_handles_empty_teams(monkeypatch):
    """Auth handles empty teams list correctly."""

    async def fake_verify(token):
        return {
            "sub": "user@example.com",
            "teams": [],
            "user": {},
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer good-token")])

    async def send(msg):
        pass

    result = await streamable_http_auth(scope, None, send)

    assert result is True

    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("email") == "user@example.com"
    assert user_ctx.get("teams") == []
    assert user_ctx.get("is_admin") is False


@pytest.mark.asyncio
async def test_streamable_http_auth_uses_email_field_fallback(monkeypatch):
    """Auth uses email field when sub is not present."""
    # Standard
    from unittest.mock import MagicMock, patch

    async def fake_verify(token):
        return {
            "email": "email_user@example.com",  # Only email, no sub
            "teams": ["team_x"],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    # Mock auth_cache to return valid membership (skip DB lookup)
    mock_auth_cache = MagicMock()
    mock_auth_cache.get_team_membership_valid_sync.return_value = True

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer good-token")])

    async def send(msg):
        pass

    with patch("mcpgateway.cache.auth_cache.get_auth_cache", return_value=mock_auth_cache):
        result = await streamable_http_auth(scope, None, send)

    assert result is True

    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("email") == "email_user@example.com"


@pytest.mark.asyncio
async def test_streamable_http_auth_handles_missing_teams_key(monkeypatch):
    """Auth handles JWT payload without teams key - returns None for unrestricted access."""

    async def fake_verify(token):
        return {
            "sub": "user@example.com",
            # No teams key - legacy token without team scoping
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer good-token")])

    async def send(msg):
        pass

    result = await streamable_http_auth(scope, None, send)

    assert result is True

    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("teams") == []  # [] = public-only (missing teams key = secure default)


@pytest.mark.asyncio
async def test_streamable_http_auth_rejects_removed_team_member(monkeypatch):
    """Auth rejects tokens for users no longer in the team (cached rejection)."""
    # Standard
    from unittest.mock import MagicMock, patch

    async def fake_verify(token):
        return {
            "sub": "removed_user@example.com",
            "teams": ["team_a"],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    # Mock auth_cache to return False (user was removed from team)
    mock_auth_cache = MagicMock()
    mock_auth_cache.get_team_membership_valid_sync.return_value = False

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer valid-but-stale-token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with patch("mcpgateway.cache.auth_cache.get_auth_cache", return_value=mock_auth_cache):
        result = await streamable_http_auth(scope, None, send)

    # Should reject with 403
    assert result is False
    assert sent and sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 403


@pytest.mark.asyncio
async def test_streamable_http_auth_validates_team_membership_on_cache_miss(monkeypatch):
    """Auth validates team membership via DB when cache misses."""
    # Standard
    from unittest.mock import MagicMock, patch

    async def fake_verify(token):
        return {
            "sub": "user@example.com",
            "teams": ["team_a", "team_b"],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    # Mock auth_cache to return None (cache miss)
    mock_auth_cache = MagicMock()
    mock_auth_cache.get_team_membership_valid_sync.return_value = None
    mock_auth_cache.set_team_membership_valid_sync = MagicMock()

    # Mock DB to return only team_a membership (missing team_b)
    mock_db = MagicMock()
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = ["team_a"]  # Only member of team_a, not team_b
    mock_execute = MagicMock()
    mock_execute.scalars.return_value = mock_scalars
    mock_db.execute.return_value = mock_execute

    mock_session_local = MagicMock()
    mock_session_local.return_value.__enter__ = MagicMock(return_value=mock_db)
    mock_session_local.return_value.__exit__ = MagicMock(return_value=False)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch("mcpgateway.cache.auth_cache.get_auth_cache", return_value=mock_auth_cache),
        patch("mcpgateway.auth.SessionLocal", mock_session_local),
    ):
        result = await streamable_http_auth(scope, None, send)

    # Should reject with 403 because user is not in team_b
    assert result is False
    assert sent and sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 403

    # Should have cached the negative result
    mock_auth_cache.set_team_membership_valid_sync.assert_called_once_with("user@example.com", ["team_a", "team_b"], False)


@pytest.mark.asyncio
async def test_streamable_http_auth_handles_null_teams(monkeypatch):
    """Auth handles JWT payload with teams: null - same as missing teams key."""

    async def fake_verify(token):
        return {
            "sub": "user@example.com",
            "teams": None,  # Explicit null - treated same as missing
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer good-token")])

    async def send(msg):
        pass

    result = await streamable_http_auth(scope, None, send)

    assert result is True

    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("teams") == []  # [] = public-only (null without is_admin = secure default)


@pytest.mark.asyncio
async def test_streamable_http_auth_top_level_is_admin(monkeypatch):
    """Auth handles top-level is_admin (legacy token format)."""

    async def fake_verify(token):
        return {
            "sub": "admin@example.com",
            "teams": [],
            "is_admin": True,  # Top-level is_admin (legacy format)
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer good-token")])

    async def send(msg):
        pass

    result = await streamable_http_auth(scope, None, send)

    assert result is True

    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("is_admin") is True  # Should recognize top-level is_admin


@pytest.mark.asyncio
async def test_streamable_http_auth_nested_is_admin_takes_precedence(monkeypatch):
    """Auth checks both top-level and nested is_admin."""

    async def fake_verify(token):
        return {
            "sub": "admin@example.com",
            "teams": [],
            "is_admin": False,  # Top-level says not admin
            "user": {"is_admin": True},  # Nested says admin
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer good-token")])

    async def send(msg):
        pass

    result = await streamable_http_auth(scope, None, send)

    assert result is True

    user_ctx = tr.user_context_var.get()
    # Either top-level OR nested is_admin should grant admin access
    assert user_ctx.get("is_admin") is True


# ---------------------------------------------------------------------------
# Mixed Content Types and Metadata Preservation Tests (PR #2517 Regression)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_with_image_content(monkeypatch):
    """Test call_tool correctly converts ImageContent with mimeType mapping and metadata."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "image"
    mock_content.data = "base64encodeddata"
    mock_content.mime_type = "image/png"
    mock_content.annotations = {"audience": ["user"]}
    mock_content.meta = {"source": "screenshot"}
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("image_tool", {})
    assert isinstance(result, list)
    assert len(result) == 1
    assert isinstance(result[0], types.ImageContent)
    assert result[0].type == "image"
    assert result[0].data == "base64encodeddata"
    assert result[0].mime_type == "image/png"  # Note: camelCase for MCP SDK
    # Annotations are converted to types.Annotations object
    assert result[0].annotations is not None
    assert result[0].annotations.audience == ["user"]


@pytest.mark.asyncio
async def test_call_tool_with_audio_content(monkeypatch):
    """Test call_tool correctly converts AudioContent with mimeType mapping and metadata."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "audio"
    mock_content.data = "base64audiodata"
    mock_content.mime_type = "audio/mp3"
    mock_content.annotations = {"priority": 1.0}
    mock_content.meta = {"duration": "30s"}
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("audio_tool", {})
    assert isinstance(result, list)
    assert len(result) == 1
    assert isinstance(result[0], types.AudioContent)
    assert result[0].type == "audio"
    assert result[0].data == "base64audiodata"
    assert result[0].mime_type == "audio/mp3"
    # Annotations are converted to types.Annotations object
    assert result[0].annotations is not None
    assert result[0].annotations.priority == 1.0


@pytest.mark.asyncio
async def test_call_tool_with_resource_link_content(monkeypatch):
    """Test call_tool correctly converts ResourceLink with all fields including size and metadata."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "resource_link"
    mock_content.uri = "file:///path/to/file.txt"
    mock_content.name = "file.txt"
    mock_content.description = "A text file"
    mock_content.mime_type = "text/plain"
    mock_content.size = 1024
    mock_content.meta = {"modified": "2025-01-01"}
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("resource_link_tool", {})
    assert isinstance(result, list)
    assert len(result) == 1
    assert isinstance(result[0], types.ResourceLink)
    assert result[0].type == "resource_link"
    assert str(result[0].uri) == "file:///path/to/file.txt"
    assert result[0].name == "file.txt"
    assert result[0].description == "A text file"
    assert result[0].mime_type == "text/plain"
    assert result[0].size == 1024  # Regression: size must be preserved


@pytest.mark.asyncio
async def test_call_tool_with_embedded_resource_content(monkeypatch):
    """Test call_tool correctly handles EmbeddedResource via model_validate."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "resource"
    mock_content.model_dump = lambda by_alias=True, mode="json": {
        "type": "resource",
        "resource": {
            "uri": "file:///embedded.txt",
            "text": "embedded content",
            "mimeType": "text/plain",
        },
    }
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("embedded_resource_tool", {})
    assert isinstance(result, list)
    assert len(result) == 1
    assert isinstance(result[0], types.EmbeddedResource)
    assert result[0].type == "resource"


@pytest.mark.asyncio
async def test_call_tool_with_mixed_content_types(monkeypatch):
    """Test call_tool correctly handles mixed content types in a single response."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()

    # Create multiple content types
    text_content = MagicMock()
    text_content.type = "text"
    text_content.text = "Hello"
    text_content.annotations = None
    text_content.meta = None

    image_content = MagicMock()
    image_content.type = "image"
    image_content.data = "imgdata"
    image_content.mime_type = "image/jpeg"
    image_content.annotations = None
    image_content.meta = None

    resource_link_content = MagicMock()
    resource_link_content.type = "resource_link"
    resource_link_content.uri = "https://example.com/file"
    resource_link_content.name = "file"
    resource_link_content.description = None
    resource_link_content.mime_type = None
    resource_link_content.size = None
    resource_link_content.meta = None

    mock_result.content = [text_content, image_content, resource_link_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("mixed_tool", {})
    assert isinstance(result, list)
    assert len(result) == 3
    assert isinstance(result[0], types.TextContent)
    assert isinstance(result[1], types.ImageContent)
    assert isinstance(result[2], types.ResourceLink)


@pytest.mark.asyncio
async def test_call_tool_preserves_text_metadata(monkeypatch):
    """Test call_tool preserves annotations and _meta for TextContent."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "Content with metadata"
    mock_content.annotations = {"audience": ["assistant"], "priority": 0.8}
    mock_content.meta = {"generated_at": "2025-01-27T12:00:00Z"}
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("metadata_tool", {})
    assert isinstance(result, list)
    assert len(result) == 1
    assert isinstance(result[0], types.TextContent)
    assert result[0].text == "Content with metadata"
    # Regression: annotations must be preserved (converted to types.Annotations object)
    assert result[0].annotations is not None
    assert result[0].annotations.audience == ["assistant"]
    assert result[0].annotations.priority == 0.8


@pytest.mark.asyncio
async def test_call_tool_handles_unknown_content_type(monkeypatch):
    """Test call_tool gracefully handles unknown content types by converting to TextContent."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "unknown_future_type"
    mock_content.model_dump = lambda by_alias=True, mode="json": {"type": "unknown_future_type", "data": "something"}
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("unknown_type_tool", {})
    assert isinstance(result, list)
    assert len(result) == 1
    # Unknown types should be converted to TextContent with JSON representation
    assert isinstance(result[0], types.TextContent)
    assert result[0].type == "text"
    assert "unknown_future_type" in result[0].text


@pytest.mark.asyncio
async def test_call_tool_handles_missing_optional_metadata(monkeypatch):
    """Test call_tool handles content without optional metadata fields (annotations, meta, size)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()

    # Content without optional attributes (simulating minimal response)
    mock_content = MagicMock(spec=["type", "text"])
    mock_content.type = "text"
    mock_content.text = "Minimal content"
    # Ensure getattr returns None for missing attributes
    del mock_content.annotations
    del mock_content.meta

    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("minimal_tool", {})
    assert isinstance(result, list)
    assert len(result) == 1
    assert isinstance(result[0], types.TextContent)
    assert result[0].text == "Minimal content"
    # Should not raise even when annotations/meta are missing
    assert result[0].annotations is None


@pytest.mark.asyncio
async def test_call_tool_resource_link_preserves_all_fields(monkeypatch):
    """Regression test: ResourceLink must preserve all fields including size and _meta (Issue #2512)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "resource_link"
    mock_content.uri = "s3://bucket/large-file.bin"
    mock_content.name = "large-file.bin"
    mock_content.description = "A large binary file"
    mock_content.mime_type = "application/octet-stream"
    mock_content.size = 10485760  # 10 MB - critical field that was being dropped
    mock_content.meta = {"checksum": "sha256:abc123", "uploaded_by": "user@example.com"}
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("s3_link_tool", {})
    assert isinstance(result, list)
    assert len(result) == 1
    resource_link = result[0]
    assert isinstance(resource_link, types.ResourceLink)

    # Verify ALL fields are preserved (this was the bug fixed in PR #2517)
    assert str(resource_link.uri) == "s3://bucket/large-file.bin"
    assert resource_link.name == "large-file.bin"
    assert resource_link.description == "A large binary file"
    assert resource_link.mime_type == "application/octet-stream"
    assert resource_link.size == 10485760  # CRITICAL: size must not be dropped


@pytest.mark.asyncio
async def test_call_tool_with_gateway_model_annotations(monkeypatch):
    """Regression test: Gateway model Annotations must be converted to dict for MCP SDK compatibility.

    mcpgateway.common.models.Annotations is a different class from mcp_types.Annotations.
    Passing gateway Annotations directly to mcp_types.TextContent raises a ValidationError.
    This test uses the actual gateway model types to verify the conversion works.
    """
    # First-Party
    from mcpgateway.common.models import Annotations as GatewayAnnotations
    from mcpgateway.common.models import TextContent as GatewayTextContent
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()

    # Create actual gateway model content with gateway Annotations (not a dict!)
    gateway_annotations = GatewayAnnotations(audience=["user"], priority=0.8)
    gateway_content = GatewayTextContent(
        type="text",
        text="Content with gateway annotations",
        annotations=gateway_annotations,
        meta={"source": "test"},
    )

    mock_result.content = [gateway_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    # This should NOT raise a ValidationError - the fix converts annotations to dict
    result = await call_tool("gateway_annotations_tool", {})

    assert isinstance(result, list)
    assert len(result) == 1
    assert isinstance(result[0], types.TextContent)
    assert result[0].text == "Content with gateway annotations"

    # Verify annotations were converted and preserved
    assert result[0].annotations is not None
    assert isinstance(result[0].annotations, types.Annotations)  # MCP SDK type, not gateway type
    assert result[0].annotations.audience == ["user"]
    assert result[0].annotations.priority == 0.8


@pytest.mark.asyncio
async def test_call_tool_with_gateway_model_image_annotations(monkeypatch):
    """Regression test: Gateway ImageContent with Annotations must be converted correctly."""
    # First-Party
    from mcpgateway.common.models import Annotations as GatewayAnnotations
    from mcpgateway.common.models import ImageContent as GatewayImageContent
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()

    # Create actual gateway model content with gateway Annotations
    gateway_annotations = GatewayAnnotations(audience=["assistant"], priority=0.5)
    gateway_content = GatewayImageContent(
        type="image",
        data="base64imagedata",
        mime_type="image/png",
        annotations=gateway_annotations,
    )

    mock_result.content = [gateway_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    # This should NOT raise a ValidationError
    result = await call_tool("gateway_image_tool", {})

    assert isinstance(result, list)
    assert len(result) == 1
    assert isinstance(result[0], types.ImageContent)
    assert result[0].data == "base64imagedata"
    assert result[0].mime_type == "image/png"

    # Verify annotations were converted
    assert result[0].annotations is not None
    assert isinstance(result[0].annotations, types.Annotations)
    assert result[0].annotations.audience == ["assistant"]
    assert result[0].annotations.priority == 0.5


# ---------------------------------------------------------------------------
# InMemoryEventStore edge cases (Lines 370, 374, 381)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_store_replay_buffer_none_after_lookup():
    """replay_events_after returns None when event exists in index but stream buffer is gone."""
    store = InMemoryEventStore(max_events_per_stream=10)
    eid = await store.store_event("s1", {"id": 1})
    # Manually remove the stream buffer but keep the event in event_index
    del store.streams["s1"]
    sent = []

    async def collector(msg):
        sent.append(msg)

    result = await store.replay_events_after(eid, collector)
    assert result is None  # Line 370: buffer is None -> return None
    assert sent == []


@pytest.mark.asyncio
async def test_event_store_replay_seq_out_of_range():
    """replay_events_after returns None when event seq_num is outside buffer range."""
    store = InMemoryEventStore(max_events_per_stream=10)
    eid1 = await store.store_event("s1", {"id": 1})
    # Manually move start_seq past the event's seq_num to simulate out-of-range
    store.streams["s1"].start_seq = 100
    store.streams["s1"].next_seq = 101
    sent = []

    async def collector(msg):
        sent.append(msg)

    result = await store.replay_events_after(eid1, collector)
    assert result is None  # Line 374: seq_num < start_seq -> return None
    assert sent == []


@pytest.mark.asyncio
async def test_event_store_replay_skips_overwritten_slot():
    """replay_events_after skips slots where entry.seq_num != expected seq (line 381)."""
    store = InMemoryEventStore(max_events_per_stream=3)
    eid1 = await store.store_event("s1", {"id": 1})
    await store.store_event("s1", {"id": 2})
    # Manually corrupt the second slot so entry.seq_num != expected seq
    buffer = store.streams["s1"]
    idx = 1 % store.max_events_per_stream
    entry = buffer.entries[idx]
    if entry is not None:
        # Create a new entry with a different seq_num to simulate overwrite
        # First-Party
        from mcpgateway.transports.streamablehttp_transport import EventEntry

        buffer.entries[idx] = EventEntry(
            event_id=entry.event_id,
            stream_id=entry.stream_id,
            message=entry.message,
            seq_num=999,  # Wrong seq_num
        )
    sent = []

    async def collector(msg):
        sent.append(msg)

    result = await store.replay_events_after(eid1, collector)
    assert result == "s1"
    assert sent == []  # Line 381: entry.seq_num != seq -> continue (skipped)


@pytest.mark.asyncio
async def test_event_store_replay_skips_none_entry():
    """replay_events_after skips slots where entry is None (line 380-381)."""
    store = InMemoryEventStore(max_events_per_stream=5)
    eid1 = await store.store_event("s1", {"id": 1})
    await store.store_event("s1", {"id": 2})
    # Manually set the second entry slot to None
    buffer = store.streams["s1"]
    idx = 1 % store.max_events_per_stream
    buffer.entries[idx] = None
    sent = []

    async def collector(msg):
        sent.append(msg)

    result = await store.replay_events_after(eid1, collector)
    assert result == "s1"
    assert sent == []  # None entry -> continue


# ---------------------------------------------------------------------------
# get_db error paths (Lines 422-443)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_db_cancelled_error():
    """get_db rolls back and closes session on CancelledError."""
    # Standard
    import asyncio

    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal") as mock_session_local:
        mock_db = MagicMock()
        mock_session_local.return_value = mock_db

        # First-Party
        from mcpgateway.transports.streamablehttp_transport import get_db

        with pytest.raises(asyncio.CancelledError):
            async with get_db():
                raise asyncio.CancelledError()

        mock_db.rollback.assert_called_once()
        mock_db.close.assert_called()


@pytest.mark.asyncio
async def test_get_db_cancelled_error_rollback_fails():
    """get_db handles rollback failure during CancelledError."""
    # Standard
    import asyncio

    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal") as mock_session_local:
        mock_db = MagicMock()
        mock_db.rollback.side_effect = Exception("rollback fail")
        mock_session_local.return_value = mock_db

        # First-Party
        from mcpgateway.transports.streamablehttp_transport import get_db

        with pytest.raises(asyncio.CancelledError):
            async with get_db():
                raise asyncio.CancelledError()

        mock_db.close.assert_called()


@pytest.mark.asyncio
async def test_get_db_cancelled_error_close_fails():
    """get_db handles close failure during CancelledError."""
    # Standard
    import asyncio

    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal") as mock_session_local:
        mock_db = MagicMock()
        # close is called twice: once in the CancelledError handler (line 431), then in finally (line 445).
        # The first call (in the handler) should fail; the second (in finally) should succeed.
        mock_db.close.side_effect = [Exception("close fail"), None]
        mock_session_local.return_value = mock_db

        # First-Party
        from mcpgateway.transports.streamablehttp_transport import get_db

        with pytest.raises(asyncio.CancelledError):
            async with get_db():
                raise asyncio.CancelledError()


@pytest.mark.asyncio
async def test_get_db_exception_rollback_fails_then_invalidate():
    """get_db calls invalidate() when rollback fails on exception."""
    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal") as mock_session_local:
        mock_db = MagicMock()
        mock_db.rollback.side_effect = Exception("rollback fail")
        mock_session_local.return_value = mock_db

        # First-Party
        from mcpgateway.transports.streamablehttp_transport import get_db

        with pytest.raises(ValueError, match="test error"):
            async with get_db():
                raise ValueError("test error")

        mock_db.rollback.assert_called_once()
        mock_db.invalidate.assert_called_once()
        mock_db.close.assert_called()


@pytest.mark.asyncio
async def test_get_db_exception_rollback_and_invalidate_both_fail():
    """get_db handles both rollback and invalidate failing on exception."""
    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal") as mock_session_local:
        mock_db = MagicMock()
        mock_db.rollback.side_effect = Exception("rollback fail")
        mock_db.invalidate.side_effect = Exception("invalidate fail")
        mock_session_local.return_value = mock_db

        # First-Party
        from mcpgateway.transports.streamablehttp_transport import get_db

        with pytest.raises(ValueError, match="test error"):
            async with get_db():
                raise ValueError("test error")

        mock_db.rollback.assert_called_once()
        mock_db.invalidate.assert_called_once()
        mock_db.close.assert_called()


# ---------------------------------------------------------------------------
# get_user_email_from_context edge cases (Line 458)
# ---------------------------------------------------------------------------


def test_get_user_email_from_context_non_dict():
    """get_user_email_from_context returns str(user) for non-dict user context."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_user_email_from_context, user_context_var

    token = user_context_var.set("someuser@test.com")
    try:
        result = get_user_email_from_context()
        assert result == "someuser@test.com"  # Line 458: str(user)
    finally:
        user_context_var.reset(token)


def test_get_user_email_from_context_empty():
    """get_user_email_from_context returns 'unknown' for empty/falsy user context."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_user_email_from_context, user_context_var

    token = user_context_var.set("")
    try:
        result = get_user_email_from_context()
        assert result == "unknown"  # Line 458: not user -> "unknown"
    finally:
        user_context_var.reset(token)


def test_get_user_email_from_context_sub_fallback():
    """get_user_email_from_context uses sub when email is not present."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_user_email_from_context, user_context_var

    token = user_context_var.set({"sub": "sub@test.com"})
    try:
        result = get_user_email_from_context()
        assert result == "sub@test.com"  # Line 457: user.get("sub")
    finally:
        user_context_var.reset(token)


def test_get_user_email_from_context_no_email_no_sub():
    """get_user_email_from_context returns 'unknown' when dict has no email or sub."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_user_email_from_context, user_context_var

    token = user_context_var.set({"teams": []})
    try:
        result = get_user_email_from_context()
        assert result == "unknown"  # Line 457: "unknown" fallback
    finally:
        user_context_var.reset(token)


# ---------------------------------------------------------------------------
# call_tool: _meta extraction edge cases (Lines 518-519)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_with_request_context_meta(monkeypatch):
    """Test call_tool extracts _meta from request context when available."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, mcp_app, tool_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "hello"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    # Mock request_context to have meta
    mock_ctx = MagicMock()
    mock_meta = MagicMock()
    mock_meta.model_dump.return_value = {"progressToken": "tok123"}
    mock_ctx.meta = mock_meta

    # Use a property mock for request_context
    type(mcp_app).request_context = property(lambda self: mock_ctx)
    try:
        result = await call_tool("mytool", {})
        assert isinstance(result, list)
        assert len(result) == 1
    finally:
        # Reset - use property that raises LookupError (original behavior)
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))


@pytest.mark.asyncio
async def test_call_tool_with_request_context_no_meta(monkeypatch):
    """Test call_tool tolerates an active request context that has no meta."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, mcp_app, tool_service, types

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "hello"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    mock_ctx = MagicMock()
    mock_ctx.meta = None

    type(mcp_app).request_context = property(lambda self: mock_ctx)
    try:
        result = await call_tool("mytool", {})
        assert isinstance(result, list)
        assert isinstance(result[0], types.TextContent)
    finally:
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))


def _plugin_context_scope():
    """Build a request whose ASGI scope carries the pre-request plugin contexts.

    Returns:
        tuple: ``(mock_ctx, global_context, context_table)`` where ``mock_ctx``
        mimics ``mcp_app.request_context`` for a request that already went
        through ``HttpAuthMiddleware``.
    """
    # Third-Party
    from cpex.framework import GlobalContext
    from cpex.framework.models import PluginContext

    global_context = GlobalContext(request_id="req-3879")
    context_table = {"AuthPlugin": PluginContext(global_context=global_context, state={"user_token": "abc"})}

    mock_ctx = MagicMock()
    mock_ctx.meta = None
    mock_ctx.request.scope = {
        "type": "http",
        "state": {"plugin_global_context": global_context, "plugin_context_table": context_table},
    }
    return mock_ctx, global_context, context_table


@pytest.mark.asyncio
async def test_call_tool_forwards_plugin_contexts_from_scope(monkeypatch):
    """Regression guard for #3879 - /mcp tool calls must carry cross-hook plugin state.

    ``HttpAuthMiddleware`` records the HTTP_PRE_REQUEST contexts on the ASGI
    scope. Without forwarding them, TOOL_PRE_INVOKE hooks reached through the
    streamable HTTP transport see an empty context, unlike the REST paths.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, mcp_app, tool_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "hello"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=("server-1", {}, {})),
    )
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    mock_ctx, global_context, context_table = _plugin_context_scope()

    type(mcp_app).request_context = property(lambda self: mock_ctx)
    try:
        await call_tool("mytool", {"foo": "bar"})
    finally:
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))

    kwargs = tool_service.invoke_tool.await_args.kwargs
    assert kwargs["plugin_global_context"] is global_context
    assert kwargs["plugin_context_table"] is context_table


@pytest.mark.asyncio
async def test_call_tool_passes_none_when_scope_has_no_plugin_contexts(monkeypatch):
    """Requests without pre-request hooks keep the previous behaviour."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, mcp_app, tool_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "hello"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=("server-1", {}, {})),
    )
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    mock_ctx = MagicMock()
    mock_ctx.meta = None
    mock_ctx.request.scope = {"type": "http", "state": {}}

    type(mcp_app).request_context = property(lambda self: mock_ctx)
    try:
        await call_tool("mytool", {"foo": "bar"})
    finally:
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))

    kwargs = tool_service.invoke_tool.await_args.kwargs
    assert kwargs["plugin_global_context"] is None
    assert kwargs["plugin_context_table"] is None


@pytest.mark.asyncio
async def test_get_plugin_contexts_returns_none_without_request_context():
    """The helper degrades to ``(None, None)`` outside an HTTP request."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_plugin_contexts_or_none

    assert _get_plugin_contexts_or_none() == (None, None)


def _malformed_scope_cases():
    """Enumerate the scope shapes the type guards in the helper must reject.

    Returns:
        list: ``(case_id, scope, expect_global, expect_table)`` tuples where the
        two ``expect_*`` flags say whether the corresponding slot should survive.
    """
    # Third-Party
    from cpex.framework import GlobalContext
    from cpex.framework.models import PluginContext

    good_global = GlobalContext(request_id="req-3879")
    good_table = {"AuthPlugin": PluginContext(global_context=good_global)}

    return [
        # ``scope`` is not a mapping at all - e.g. a transport that is not ASGI driven.
        ("scope_not_a_dict", object(), False, False),
        # ``state`` absent: an ASGI server that does not support lifespan state.
        ("state_missing", {"type": "http"}, False, False),
        # ``state`` present but not a mapping.
        ("state_not_a_dict", {"type": "http", "state": ["not", "a", "dict"]}, False, False),
        # Wrong type in one slot must not poison the other.
        ("global_context_wrong_type", {"type": "http", "state": {"plugin_global_context": "not-a-context", "plugin_context_table": good_table}}, False, True),
        ("context_table_wrong_type", {"type": "http", "state": {"plugin_global_context": good_global, "plugin_context_table": ["not", "a", "table"]}}, True, False),
        # Explicit ``None`` values are the normal "no pre-request hooks ran" case.
        ("both_none", {"type": "http", "state": {"plugin_global_context": None, "plugin_context_table": None}}, False, False),
    ]


_MALFORMED_SCOPE_CASES = _malformed_scope_cases()


@pytest.mark.parametrize("case_id,scope,expect_global,expect_table", _MALFORMED_SCOPE_CASES, ids=[c[0] for c in _MALFORMED_SCOPE_CASES])
def test_get_plugin_contexts_rejects_malformed_scope_state(case_id, scope, expect_global, expect_table):
    """Malformed ``scope["state"]`` must degrade to ``None`` instead of leaking junk.

    The helper feeds the service layer directly, which in turn hands the values
    to the plugin manager. Passing a wrongly typed object through would surface
    as an opaque failure deep inside a hook, so each slot is type-guarded
    independently - a bad ``plugin_global_context`` must not discard an
    otherwise valid ``plugin_context_table``.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_plugin_contexts_or_none, mcp_app

    mock_ctx = MagicMock()
    mock_ctx.request.scope = scope

    type(mcp_app).request_context = property(lambda self: mock_ctx)
    try:
        global_context, context_table = _get_plugin_contexts_or_none()
    finally:
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))

    assert (global_context is not None) is expect_global, f"{case_id}: unexpected global context {global_context!r}"
    assert (context_table is not None) is expect_table, f"{case_id}: unexpected context table {context_table!r}"


def test_get_plugin_contexts_swallows_unexpected_request_context_errors(caplog):
    """A non-``LookupError`` while resolving the request context degrades to ``(None, None)``.

    ``LookupError`` is the documented "no active request" signal; anything else
    is a defect somewhere below the transport. The helper must never turn that
    into a 500 on ``/mcp`` - it logs at debug level and behaves exactly as if no
    pre-request hooks had run.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_plugin_contexts_or_none, mcp_app

    def _explode(self):
        raise RuntimeError("request context unavailable")

    type(mcp_app).request_context = property(_explode)
    try:
        with caplog.at_level("DEBUG", logger="mcpgateway.transports.streamablehttp_transport"):
            result = _get_plugin_contexts_or_none()
    finally:
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))

    assert result == (None, None)
    assert "request context unavailable" in caplog.text


@pytest.mark.asyncio
async def test_get_prompt_forwards_plugin_contexts_from_scope(monkeypatch):
    """``get_prompt`` on /mcp must carry cross-hook plugin state like ``call_tool``.

    Same gap as #3879 for ``PROMPT_PRE_FETCH``: the REST handler forwards the
    contexts, the streamable HTTP transport did not.
    """
    # Third-Party
    from mcp.types import PromptMessage, TextContent

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt, mcp_app, prompt_service

    mock_result = MagicMock()
    mock_result.messages = [PromptMessage(role="user", content=TextContent(type="text", text="hi"))]
    mock_result.description = "desc"

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=("server-1", {}, {})),
    )
    monkeypatch.setattr(prompt_service, "get_prompt", AsyncMock(return_value=mock_result))

    mock_ctx, global_context, context_table = _plugin_context_scope()

    type(mcp_app).request_context = property(lambda self: mock_ctx)
    try:
        await get_prompt("my_prompt", {"a": "b"})
    finally:
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))

    kwargs = prompt_service.get_prompt.await_args.kwargs
    assert kwargs["plugin_global_context"] is global_context
    assert kwargs["plugin_context_table"] is context_table


@pytest.mark.asyncio
async def test_get_prompt_passes_modern_progress_relay(monkeypatch):
    """The get_prompt handler hands the modern-only progress relay to the service."""
    # First-Party
    from mcpgateway.transports import streamablehttp_transport as tr

    mock_result = MagicMock()
    mock_result.messages = []
    mock_result.description = "desc"

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    relay = MagicMock(drain=AsyncMock())
    relay_calls = []

    def fake_relay(**kwargs):
        relay_calls.append(kwargs)
        return relay

    monkeypatch.setattr(tr, "get_db", fake_get_db)
    monkeypatch.setattr(tr, "_get_request_context_or_default", AsyncMock(return_value=("server-1", {}, {})))
    monkeypatch.setattr(tr.prompt_service, "get_prompt", AsyncMock(return_value=mock_result))
    monkeypatch.setattr(tr, "_downstream_progress_relay", fake_relay)

    await tr.get_prompt("my_prompt", {"a": "b"})

    assert tr.prompt_service.get_prompt.await_args.kwargs["progress_callback"] is relay
    assert relay_calls == [{}]
    relay.drain.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_read_resource_forwards_plugin_contexts_from_scope(monkeypatch):
    """``read_resource`` on /mcp must carry cross-hook plugin state like ``call_tool``.

    Same gap as #3879 for ``RESOURCE_PRE_FETCH``: the REST handler forwards the
    contexts, the streamable HTTP transport did not.
    """
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import mcp_app, read_resource, resource_service

    mock_result = MagicMock()
    mock_result.text = "resource content"
    mock_result.blob = None

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=("server-1", {}, {})),
    )
    monkeypatch.setattr(resource_service, "read_resource", AsyncMock(return_value=mock_result))

    mock_ctx, global_context, context_table = _plugin_context_scope()

    type(mcp_app).request_context = property(lambda self: mock_ctx)
    try:
        await read_resource(AnyUrl("file:///test.txt"))
    finally:
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))

    kwargs = resource_service.read_resource.await_args.kwargs
    assert kwargs["plugin_global_context"] is global_context
    assert kwargs["plugin_context_table"] is context_table


# ---------------------------------------------------------------------------
# End-to-end reproduction of #3879 against a real PluginManager.
#
# The forwarding tests above assert *which objects* the transport hands to the
# service layer. The tests below assert those objects are actually sufficient
# for the real plugin manager to resolve cross-hook state, using the shared
# ``CrossHookContextPlugin`` fixture - it raises ``ValueError`` the moment a
# hook cannot see what an earlier hook stored, so reaching the assertions is
# the guarantee.
# ---------------------------------------------------------------------------

_CROSS_HOOK_CONFIG = "plugins/fixtures/configs/cross_hook_context.yaml"


@asynccontextmanager
async def _cross_hook_plugin_session():
    """Run the HTTP hooks of ``CrossHookContextPlugin`` and expose their contexts.

    Mirrors what ``HttpAuthMiddleware`` and the RBAC layer do before the MCP SDK
    takes over: ``HTTP_PRE_REQUEST`` then ``HTTP_AUTH_CHECK_PERMISSION``, with
    the resulting contexts stashed on the ASGI scope.

    Yields:
        tuple: ``(manager, mock_ctx, global_context, context_table)`` where
        ``mock_ctx`` mimics ``mcp_app.request_context`` for that request.
    """
    # Standard
    from pathlib import Path

    # Third-Party
    from cpex.framework import HttpAuthCheckPermissionPayload, HttpHookType, PluginManager

    # First-Party
    from mcpgateway.middleware.http_auth_middleware import run_pre_request_hooks

    config_file = Path(__file__).parent.parent / _CROSS_HOOK_CONFIG

    # ``PluginManager`` is a Borg singleton - reset around the session so the
    # shared state never leaks into the rest of this module.
    PluginManager.reset()
    manager = PluginManager(str(config_file))
    await manager.initialize()
    try:
        _headers, global_context, context_table = await run_pre_request_hooks(
            plugin_manager=manager,
            headers={"authorization": "Bearer test-token"},
            path="/mcp",
            method="POST",
            client_host="127.0.0.1",
            client_port=54321,
        )
        assert global_context is not None and context_table

        _perm_result, context_table = await manager.invoke_hook(
            HttpHookType.HTTP_AUTH_CHECK_PERMISSION,
            payload=HttpAuthCheckPermissionPayload(user_email="user@example.com", permission="tools.read"),
            global_context=global_context,
            local_contexts=context_table,
        )

        mock_ctx = MagicMock()
        mock_ctx.meta = None
        mock_ctx.request.scope = {
            "type": "http",
            "state": {"plugin_global_context": global_context, "plugin_context_table": context_table},
        }
        yield manager, mock_ctx, global_context, context_table
    finally:
        await manager.shutdown()
        PluginManager.reset()


def _e2e_transport_patches(monkeypatch):
    """Stub the database session and request-context resolution for the e2e tests.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
    """

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=("server-1", {}, {})),
    )


async def _dispatch_pre_hook(manager, hook_type, payload, kwargs, sink):
    """Invoke a pre-hook with the contexts a transport handler forwarded.

    This is the same dispatch the service layer performs (see
    ``ToolService.invoke_tool``, ``PromptService.get_prompt`` and
    ``ResourceService.read_resource``); only the database-backed lookup around
    it is stubbed out.

    Args:
        manager: The initialised ``PluginManager``.
        hook_type: Which pre-hook to run.
        payload: The hook payload.
        kwargs: Keyword arguments captured from the transport handler.
        sink: Dict that receives the context table the hook produced.
    """
    _result, table = await manager.invoke_hook(
        hook_type,
        payload=payload,
        global_context=kwargs["plugin_global_context"],
        local_contexts=kwargs["plugin_context_table"],
        violations_as_exceptions=True,
    )
    sink.update(table or {})


def _assert_http_state_visible(contexts, global_context):
    """Assert the state written by the HTTP hooks reached the MCP hook.

    Args:
        contexts: Context table produced by the MCP pre-hook.
        global_context: The global context shared by every hook of the request.

    Returns:
        dict: The plugin state, for hook-specific assertions.
    """
    assert contexts, "the MCP pre-hook produced no context table"
    state = next(iter(contexts.values())).state
    assert state["http_timestamp"] == "2025-01-01T00:00:00Z"
    assert state["http_request_path"] == "/mcp"
    assert state["permission_checked"] is True
    assert global_context.state["shared_request_id"] == global_context.request_id
    return state


@pytest.mark.asyncio
async def test_call_tool_cross_hook_sharing_end_to_end_with_real_plugin(monkeypatch):
    """The issue's own repro: HTTP_PRE_REQUEST state must reach TOOL_PRE_INVOKE over /mcp."""
    # Third-Party
    from cpex.framework import HttpHeaderPayload, ToolHookType, ToolPreInvokePayload

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, mcp_app, tool_service

    _e2e_transport_patches(monkeypatch)
    tool_contexts = {}

    async with _cross_hook_plugin_session() as (manager, mock_ctx, global_context, _table):

        async def fake_invoke_tool(**kwargs):
            """Stand in for the DB-backed tool lookup; run the real pre-hook.

            Args:
                **kwargs: Arguments forwarded by ``call_tool``.

            Returns:
                MagicMock: A minimal successful tool result.
            """
            await _dispatch_pre_hook(
                manager,
                ToolHookType.TOOL_PRE_INVOKE,
                ToolPreInvokePayload(name=kwargs["name"], args=kwargs["arguments"], headers=HttpHeaderPayload(root={})),
                kwargs,
                tool_contexts,
            )
            tool_result = MagicMock()
            content = MagicMock()
            content.type = "text"
            content.text = "ok"
            content.annotations = None
            content.meta = None
            tool_result.content = [content]
            tool_result.structured_content = None
            tool_result.model_dump = lambda by_alias=True: {}
            return tool_result

        monkeypatch.setattr(tool_service, "invoke_tool", fake_invoke_tool)

        type(mcp_app).request_context = property(lambda self: mock_ctx)
        try:
            await call_tool("test_cross_hook_tool", {"foo": "bar"})
        finally:
            type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))

        state = _assert_http_state_visible(tool_contexts, global_context)
        assert state["tool_name"] == "test_cross_hook_tool"


@pytest.mark.asyncio
async def test_get_prompt_cross_hook_sharing_end_to_end_with_real_plugin(monkeypatch):
    """HTTP_PRE_REQUEST state must reach PROMPT_PRE_FETCH over /mcp."""
    # Third-Party
    from cpex.framework import PromptHookType, PromptPrehookPayload
    from mcp.types import PromptMessage, TextContent

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt, mcp_app, prompt_service

    _e2e_transport_patches(monkeypatch)
    prompt_contexts = {}

    async with _cross_hook_plugin_session() as (manager, mock_ctx, global_context, _table):

        async def fake_get_prompt(**kwargs):
            """Stand in for the DB-backed prompt lookup; run the real pre-hook.

            Args:
                **kwargs: Arguments forwarded by ``get_prompt``.

            Returns:
                MagicMock: A minimal successful prompt result.
            """
            await _dispatch_pre_hook(
                manager,
                PromptHookType.PROMPT_PRE_FETCH,
                PromptPrehookPayload(prompt_id=kwargs["prompt_id"], args=kwargs["arguments"]),
                kwargs,
                prompt_contexts,
            )
            prompt_result = MagicMock()
            prompt_result.messages = [PromptMessage(role="user", content=TextContent(type="text", text="hi"))]
            prompt_result.description = "desc"
            return prompt_result

        monkeypatch.setattr(prompt_service, "get_prompt", fake_get_prompt)

        type(mcp_app).request_context = property(lambda self: mock_ctx)
        try:
            await get_prompt("test_cross_hook_prompt", {"a": "b"})
        finally:
            type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))

        state = _assert_http_state_visible(prompt_contexts, global_context)
        assert state["prompt_id"] == "test_cross_hook_prompt"


@pytest.mark.asyncio
async def test_read_resource_cross_hook_sharing_end_to_end_with_real_plugin(monkeypatch):
    """HTTP_PRE_REQUEST state must reach RESOURCE_PRE_FETCH over /mcp."""
    # Third-Party
    from cpex.framework import ResourceHookType, ResourcePreFetchPayload
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import mcp_app, read_resource, resource_service

    _e2e_transport_patches(monkeypatch)
    resource_contexts = {}

    async with _cross_hook_plugin_session() as (manager, mock_ctx, global_context, _table):

        async def fake_read_resource(**kwargs):
            """Stand in for the DB-backed resource lookup; run the real pre-hook.

            Args:
                **kwargs: Arguments forwarded by ``read_resource``.

            Returns:
                MagicMock: A minimal successful text resource.
            """
            await _dispatch_pre_hook(
                manager,
                ResourceHookType.RESOURCE_PRE_FETCH,
                ResourcePreFetchPayload(uri=kwargs["resource_uri"], metadata={}),
                kwargs,
                resource_contexts,
            )
            resource_result = MagicMock()
            resource_result.text = "resource content"
            resource_result.blob = None
            return resource_result

        monkeypatch.setattr(resource_service, "read_resource", fake_read_resource)

        type(mcp_app).request_context = property(lambda self: mock_ctx)
        try:
            await read_resource(AnyUrl("file:///cross-hook.txt"))
        finally:
            type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))

        state = _assert_http_state_visible(resource_contexts, global_context)
        assert state["resource_uri"] == "file:///cross-hook.txt"


def _pre_fix_failure_cases():
    """Enumerate the MCP pre-hooks and the error each raises without forwarded contexts.

    Returns:
        list: ``(hook_type, payload_factory, expected_message)`` tuples.
    """
    # Third-Party
    from cpex.framework import HttpHeaderPayload, PromptHookType, PromptPrehookPayload, ResourceHookType, ResourcePreFetchPayload, ToolHookType, ToolPreInvokePayload

    return [
        (ToolHookType.TOOL_PRE_INVOKE, lambda: ToolPreInvokePayload(name="t", args={}, headers=HttpHeaderPayload(root={})), "http_timestamp not found in tool hook"),
        (PromptHookType.PROMPT_PRE_FETCH, lambda: PromptPrehookPayload(prompt_id="p", args={}), "http_timestamp not found in prompt hook"),
        (ResourceHookType.RESOURCE_PRE_FETCH, lambda: ResourcePreFetchPayload(uri="file:///r.txt", metadata={}), "http_timestamp not found in resource hook"),
    ]


_PRE_FIX_FAILURE_CASES = _pre_fix_failure_cases()


@pytest.mark.asyncio
@pytest.mark.parametrize("hook_type,payload_factory,expected_message", _PRE_FIX_FAILURE_CASES, ids=[str(c[0]) for c in _PRE_FIX_FAILURE_CASES])
async def test_cross_hook_plugin_fails_without_forwarded_contexts(hook_type, payload_factory, expected_message):
    """Negative control: dropping the contexts reproduces the #3879 failure for every hook.

    Guards the guard - without this, the end-to-end tests above would still pass
    if the fixture plugin silently stopped checking for earlier hook state.
    This is precisely the pre-fix behaviour: the MCP pre-hook reached with
    ``local_contexts=None`` because /mcp never read them off the scope.
    """
    # Third-Party
    from cpex.framework.errors import PluginError

    async with _cross_hook_plugin_session() as (manager, _mock_ctx, global_context, _table):
        with pytest.raises(PluginError) as exc_info:
            await manager.invoke_hook(
                hook_type,
                payload=payload_factory(),
                global_context=global_context,
                local_contexts=None,
                violations_as_exceptions=True,
            )

        assert expected_message in str(exc_info.value)


@pytest.mark.asyncio
async def test_call_tool_apps_client_still_requires_model_visibility(monkeypatch):
    """Apps-capable clients must use AppBridge for app-visible helper tools."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, mcp_app, tool_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "submitted"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}
    captured_kwargs = {}

    async def mock_invoke(db, name, arguments, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    client_params = SimpleNamespace(
        capabilities=SimpleNamespace(
            extensions={
                MCP_UI_EXTENSION: {
                    "mimeTypes": ["text/html;profile=mcp-app"],
                }
            }
        )
    )
    mock_ctx = SimpleNamespace(meta=None, session=SimpleNamespace(client_params=client_params))

    monkeypatch.setattr("mcpgateway.services.mcp_apps.settings.mcpgateway_mcp_apps_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", mock_invoke)

    with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
        result = await call_tool("submit_contact_form", {"name": "Ada"})

    assert isinstance(result, list)
    assert captured_kwargs["require_model_visible"] is True
    assert "require_client_visible" not in captured_kwargs


# ---------------------------------------------------------------------------
# call_tool: admin bypass and team scoping in call_tool (Lines 532, 534-544)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_admin_bypass(monkeypatch):
    """Test call_tool admin bypass preserves user_email for unrestricted admin."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, user_context_var

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "admin result"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_invoke(db, name, arguments, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", mock_invoke)

    # Set admin context with teams=None (unrestricted)
    token = user_context_var.set({"email": "admin@test.com", "teams": None, "is_admin": True})
    try:
        result = await call_tool("mytool", {"arg": "val"})
        assert isinstance(result, list)
        # Admin bypass: user_email preserved for downstream RBAC
        assert captured_kwargs["user_email"] == "admin@test.com"
        assert captured_kwargs["token_teams"] is None  # Unrestricted
    finally:
        user_context_var.reset(token)


@pytest.mark.asyncio
async def test_call_tool_non_admin_no_teams_gets_public_only(monkeypatch):
    """Test call_tool sets token_teams=[] for non-admin without teams (line 534-535)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, user_context_var

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "public result"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_invoke(db, name, arguments, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", mock_invoke)

    # Set non-admin context with teams=None
    token = user_context_var.set({"email": "user@test.com", "teams": None, "is_admin": False})
    try:
        result = await call_tool("mytool", {"arg": "val"})
        assert isinstance(result, list)
        # Non-admin without teams -> public-only
        assert captured_kwargs["token_teams"] == []
    finally:
        user_context_var.reset(token)


@pytest.mark.asyncio
async def test_call_tool_with_mcp_session_header(monkeypatch):
    """Test call_tool extracts mcp-session-id from request headers (lines 543-544)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, tool_service, user_context_var

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "result"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))
    # Disable session affinity to avoid forwarding code
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)

    # Set request headers with mcp-session-id
    headers_token = request_headers_var.set({"mcp-session-id": "session-123", "Authorization": "Bearer tok"})
    user_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})
    try:
        result = await call_tool("mytool", {})
        assert isinstance(result, list)
    finally:
        request_headers_var.reset(headers_token)
        user_context_var.reset(user_token)


# ---------------------------------------------------------------------------
# list_tools: admin bypass branch (Lines 789, 791->794)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_tools_admin_bypass(monkeypatch):
    """Test list_tools admin bypass with teams=None."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_tools, server_id_var, tool_service, user_context_var

    mock_db = MagicMock()
    mock_tool = MagicMock()
    mock_tool.name = "admin_tool"
    mock_tool.title = None
    mock_tool.description = "admin tool desc"
    mock_tool.input_schema = {"type": "object"}
    mock_tool.output_schema = None
    mock_tool.annotations = {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_list_tools(db, include_inactive=False, limit=0, **kwargs):
        captured_kwargs.update(kwargs)
        return ([mock_tool], None)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "list_tools", mock_list_tools)

    server_token = server_id_var.set(None)
    user_token = user_context_var.set({"email": "admin@test.com", "teams": None, "is_admin": True})
    try:
        result = await list_tools()
        assert len(result) == 1
        assert result[0].name == "admin_tool"
        # Admin bypass: user_email preserved, token_teams should be None
        assert captured_kwargs["user_email"] == "admin@test.com"
        assert captured_kwargs["token_teams"] is None
    finally:
        server_id_var.reset(server_token)
        user_context_var.reset(user_token)


@pytest.mark.asyncio
async def test_list_tools_non_admin_no_teams(monkeypatch):
    """Test list_tools non-admin with teams=None gets public-only (line 791->794)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_tools, server_id_var, tool_service, user_context_var

    mock_db = MagicMock()
    mock_tool = MagicMock()
    mock_tool.name = "public_tool"
    mock_tool.title = None
    mock_tool.description = "public tool desc"
    mock_tool.input_schema = {"type": "object"}
    mock_tool.output_schema = None
    mock_tool.annotations = {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_list_tools(db, include_inactive=False, limit=0, **kwargs):
        captured_kwargs.update(kwargs)
        return ([mock_tool], None)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "list_tools", mock_list_tools)

    server_token = server_id_var.set(None)
    user_token = user_context_var.set({"email": "user@test.com", "teams": None, "is_admin": False})
    try:
        result = await list_tools()
        assert len(result) == 1
        # Non-admin: token_teams should be [] (public-only)
        assert captured_kwargs["token_teams"] == []
    finally:
        server_id_var.reset(server_token)
        user_context_var.reset(user_token)


# ---------------------------------------------------------------------------
# list_prompts: admin bypass branches (Lines 841, 843->846)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_prompts_admin_bypass(monkeypatch):
    """Test list_prompts admin bypass with teams=None."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_prompts, prompt_service, server_id_var, user_context_var

    mock_db = MagicMock()
    mock_prompt = MagicMock()
    mock_prompt.name = "admin_prompt"
    mock_prompt.title = None
    mock_prompt.description = "admin prompt desc"
    mock_prompt.arguments = []

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_list_prompts(db, include_inactive=False, limit=0, **kwargs):
        captured_kwargs.update(kwargs)
        return ([mock_prompt], None)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "list_prompts", mock_list_prompts)

    server_token = server_id_var.set(None)
    user_token = user_context_var.set({"email": "admin@test.com", "teams": None, "is_admin": True})
    try:
        result = await list_prompts()
        assert len(result) == 1
        assert captured_kwargs["user_email"] == "admin@test.com"
        assert captured_kwargs["token_teams"] is None
    finally:
        server_id_var.reset(server_token)
        user_context_var.reset(user_token)


# ---------------------------------------------------------------------------
# get_prompt: admin bypass and _meta extraction (Lines 897, 899->902, 906-907)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_prompt_admin_bypass(monkeypatch):
    """Test get_prompt admin bypass with teams=None (line 897)."""
    # Third-Party
    from mcp_types import PromptMessage, TextContent

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt, prompt_service, types, user_context_var

    mock_db = MagicMock()
    mock_message = PromptMessage(role="user", content=TextContent(type="text", text="admin prompt"))
    mock_result = MagicMock()
    mock_result.messages = [mock_message]
    mock_result.description = "admin prompt desc"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_get_prompt(db, prompt_id, arguments=None, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "get_prompt", mock_get_prompt)

    user_token = user_context_var.set({"email": "admin@test.com", "teams": None, "is_admin": True})
    try:
        result = await get_prompt("test_prompt", {"arg1": "val1"})
        assert isinstance(result, types.GetPromptResult)
        assert captured_kwargs["user"] == "admin@test.com"  # Admin bypass preserves email
        assert captured_kwargs["token_teams"] is None
    finally:
        user_context_var.reset(user_token)


@pytest.mark.asyncio
async def test_get_prompt_non_admin_no_teams(monkeypatch):
    """Test get_prompt non-admin with teams=None gets public-only (line 899->902)."""
    # Third-Party
    from mcp_types import PromptMessage, TextContent

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt, prompt_service, types, user_context_var

    mock_db = MagicMock()
    mock_message = PromptMessage(role="user", content=TextContent(type="text", text="public"))
    mock_result = MagicMock()
    mock_result.messages = [mock_message]
    mock_result.description = "desc"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_get_prompt(db, prompt_id, arguments=None, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "get_prompt", mock_get_prompt)

    user_token = user_context_var.set({"email": "user@test.com", "teams": None, "is_admin": False})
    try:
        result = await get_prompt("test_prompt")
        assert isinstance(result, types.GetPromptResult)
        assert captured_kwargs["token_teams"] == []  # public-only
    finally:
        user_context_var.reset(user_token)


# ---------------------------------------------------------------------------
# list_resources: admin bypass (Lines 966, 968->971)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_resources_admin_bypass(monkeypatch):
    """Test list_resources admin bypass with teams=None (line 966)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resources, resource_service, server_id_var, user_context_var

    mock_db = MagicMock()
    mock_resource = MagicMock()
    mock_resource.uri = "file:///admin.txt"
    mock_resource.name = "admin resource"
    mock_resource.title = None
    mock_resource.description = "admin desc"
    mock_resource.mime_type = "text/plain"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_list_resources(db, include_inactive=False, limit=0, **kwargs):
        captured_kwargs.update(kwargs)
        return ([mock_resource], None)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "list_resources", mock_list_resources)

    server_token = server_id_var.set(None)
    user_token = user_context_var.set({"email": "admin@test.com", "teams": None, "is_admin": True})
    try:
        result = await list_resources()
        assert len(result) == 1
        assert captured_kwargs["user_email"] == "admin@test.com"
        assert captured_kwargs["token_teams"] is None
    finally:
        server_id_var.reset(server_token)
        user_context_var.reset(user_token)


# ---------------------------------------------------------------------------
# read_resource: admin bypass and blob return (Lines 1021, 1023->1026, 1030-1031, 1053)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_resource_admin_bypass(monkeypatch):
    """Test read_resource admin bypass with teams=None (line 1021)."""
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import read_resource, resource_service, user_context_var

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_result.text = "admin resource content"
    mock_result.blob = None

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_read_resource(db, resource_uri, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "read_resource", mock_read_resource)

    user_token = user_context_var.set({"email": "admin@test.com", "teams": None, "is_admin": True})
    try:
        test_uri = AnyUrl("file:///admin.txt")
        result = await read_resource(test_uri)
        assert _read_content(result) == "admin resource content"
        assert captured_kwargs["user"] == "admin@test.com"
        assert captured_kwargs["token_teams"] is None
    finally:
        user_context_var.reset(user_token)


@pytest.mark.asyncio
@pytest.mark.parametrize("blob", [b"binary content here", b""])
async def test_read_resource_returns_blob(monkeypatch, blob):
    """Test read_resource returns blob content when available (line 1053)."""
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import read_resource, resource_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_result.blob = blob
    mock_result.text = None

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "read_resource", AsyncMock(return_value=mock_result))

    test_uri = AnyUrl("file:///binary.bin")
    result = await read_resource(test_uri)
    assert _read_content(result) == blob


# ---------------------------------------------------------------------------
# list_resource_templates error paths (Lines 1106-1111)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_resource_templates_inner_exception(monkeypatch):
    """Test list_resource_templates returns [] on inner service exception (line 1106-1108)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resource_templates, resource_service, user_context_var

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "list_resource_templates", AsyncMock(side_effect=Exception("inner fail")))

    user_token = user_context_var.set({"email": "user@test.com", "teams": [], "is_admin": False})
    try:
        result = await list_resource_templates()
        assert result == []
    finally:
        user_context_var.reset(user_token)


@pytest.mark.asyncio
async def test_list_resource_templates_outer_exception(monkeypatch, caplog):
    """Test list_resource_templates returns [] on outer exception (line 1109-1111)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resource_templates, user_context_var

    @asynccontextmanager
    async def failing_get_db():
        raise Exception("db fail!")
        yield  # pragma: no cover

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", failing_get_db)

    user_token = user_context_var.set({"email": "user@test.com", "teams": [], "is_admin": False})
    try:
        with caplog.at_level("ERROR"):
            result = await list_resource_templates()
            assert result == []
            assert "Error listing resource templates" in caplog.text
    finally:
        user_context_var.reset(user_token)


# ---------------------------------------------------------------------------
# set_logging_level (Lines 1131-1148)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_logging_level_debug():
    """Test set_logging_level with debug level."""
    # Third-Party
    import mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    with patch("mcpgateway.transports.streamablehttp_transport.logging_service") as mock_ls:
        mock_ls.set_level = AsyncMock()
        result = await set_logging_level(None, types.SetLevelRequestParams(level="debug"))
        assert isinstance(result, mcp_types.EmptyResult)
        mock_ls.set_level.assert_called_once()


@pytest.mark.asyncio
async def test_set_logging_level_warning():
    """Test set_logging_level with warning level."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    with patch("mcpgateway.transports.streamablehttp_transport.logging_service") as mock_ls:
        mock_ls.set_level = AsyncMock()
        result = await set_logging_level(None, types.SetLevelRequestParams(level="warning"))
        assert isinstance(result, mcp_types.EmptyResult)
        mock_ls.set_level.assert_called_once()


@pytest.mark.asyncio
async def test_set_logging_level_error():
    """Test set_logging_level with error level."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    with patch("mcpgateway.transports.streamablehttp_transport.logging_service") as mock_ls:
        mock_ls.set_level = AsyncMock()
        result = await set_logging_level(None, types.SetLevelRequestParams(level="error"))
        assert isinstance(result, mcp_types.EmptyResult)


@pytest.mark.asyncio
async def test_set_logging_level_critical():
    """Test set_logging_level with critical level."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    with patch("mcpgateway.transports.streamablehttp_transport.logging_service") as mock_ls:
        mock_ls.set_level = AsyncMock()
        result = await set_logging_level(None, types.SetLevelRequestParams(level="critical"))
        assert isinstance(result, mcp_types.EmptyResult)


@pytest.mark.asyncio
async def test_set_logging_level_notice():
    """Test set_logging_level with notice maps to INFO."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.common.models import LogLevel
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    with patch("mcpgateway.transports.streamablehttp_transport.logging_service") as mock_ls:
        mock_ls.set_level = AsyncMock()
        result = await set_logging_level(None, types.SetLevelRequestParams(level="notice"))
        assert isinstance(result, mcp_types.EmptyResult)
        mock_ls.set_level.assert_called_once_with(LogLevel.INFO)


@pytest.mark.asyncio
async def test_set_logging_level_unknown_defaults_to_info():
    """Test set_logging_level with unknown level defaults to INFO."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.common.models import LogLevel
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    with patch("mcpgateway.transports.streamablehttp_transport.logging_service") as mock_ls:
        mock_ls.set_level = AsyncMock()
        # MCP v2 validates level as Literal; bypass validation to test fallback logic
        bad_params = types.SetLevelRequestParams.model_construct(level="unknown_level")
        result = await set_logging_level(None, bad_params)
        assert isinstance(result, mcp_types.EmptyResult)
        mock_ls.set_level.assert_called_once_with(LogLevel.INFO)


@pytest.mark.asyncio
async def test_set_logging_level_exception():
    """Test set_logging_level returns EmptyResult on exception."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    with patch("mcpgateway.transports.streamablehttp_transport.logging_service") as mock_ls:
        mock_ls.set_level = AsyncMock(side_effect=Exception("level error"))
        result = await set_logging_level(None, types.SetLevelRequestParams(level="info"))
        assert isinstance(result, mcp_types.EmptyResult)


@pytest.mark.asyncio
async def test_set_logging_level_requires_servers_use(monkeypatch):
    """logging/setLevel requires admin.system_config permission for authenticated users."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(
            return_value=(
                "server-1",
                {},
                {"email": "dev@example.com", "teams": [], "is_admin": False, "is_authenticated": True},
            )
        ),
    )
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_server_oauth_enforcement", AsyncMock())
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._check_streamable_permission",
        AsyncMock(return_value=False),
    )

    mock_logging_service = MagicMock()
    mock_logging_service.set_level = AsyncMock()
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.logging_service", mock_logging_service)

    # Should raise PermissionError for non-admin user without admin.system_config
    with pytest.raises(PermissionError, match="Access denied"):
        await set_logging_level(None, types.SetLevelRequestParams(level="info"))
    mock_logging_service.set_level.assert_not_called()


@pytest.mark.asyncio
async def test_set_logging_level_admin_allowed(monkeypatch):
    """logging/setLevel succeeds when the caller has admin.system_config permission."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(
            return_value=(
                "server-1",
                {},
                {"email": "admin@example.com", "teams": None, "is_admin": True, "is_authenticated": True},
            )
        ),
    )
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_server_oauth_enforcement", AsyncMock())
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._check_streamable_permission",
        AsyncMock(return_value=True),
    )

    mock_logging_service = MagicMock()
    mock_logging_service.set_level = AsyncMock()
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.logging_service", mock_logging_service)

    result = await set_logging_level(None, types.SetLevelRequestParams(level="info"))
    assert isinstance(result, mcp_types.EmptyResult)
    mock_logging_service.set_level.assert_called_once()


# ---------------------------------------------------------------------------
# complete function (Lines 1177-1221)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_complete_dict_result(monkeypatch):
    """Test complete returns Completion from dict result (line 1188-1190)."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    mock_result = {"completion": {"values": ["val1", "val2"], "total": 2, "hasMore": False}}
    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value=mock_result)

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        result = await complete(ref, argument)
        assert isinstance(result, mcp_types.CompleteResult)
        assert result.completion.values == ["val1", "val2"]


@pytest.mark.asyncio
async def test_complete_forwards_request_metadata(monkeypatch):
    """Forward request metadata to the completion service."""
    # Third-Party
    import mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value={"completion": {"values": [], "total": 0, "hasMore": False}})
        await complete(
            mcp_types.PromptReference(type="ref/prompt", name="test"),
            {"name": "arg", "value": "v"},
            meta={"trace": "completion-1"},
        )

    assert mock_cs.handle_completion.await_args.args[1]["_meta"] == {"trace": "completion-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_server_id, expected",
    [
        pytest.param("default_server_id", None, id="global-mcp-sentinel"),
        pytest.param(None, None, id="no-server"),
        pytest.param("server-1", "server-1", id="named-server"),
    ],
)
async def test_complete_passes_only_a_real_server_id_to_the_service(monkeypatch, request_server_id, expected):
    """The unscoped /mcp endpoint sends the "default_server_id" sentinel. Completion treats it as no server, so it stays gateway-wide."""
    monkeypatch.setattr(tr, "_check_streamable_permission", AsyncMock(return_value=True))
    # Third-Party
    import mcp_types as mcp_types

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=(request_server_id, {}, {"email": "viewer@example.com", "teams": [], "is_admin": False, "is_authenticated": True})),
    )
    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value={"completion": {"values": [], "total": 0, "hasMore": False}})
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": ""}

        await tr.complete(mcp_types.PromptReference(type="ref/prompt", name="test"), argument)

    assert mock_cs.handle_completion.await_args.kwargs["server_id"] == expected


@pytest.mark.asyncio
async def test_complete_defaults_non_admin_without_teams_to_public_only_scope(monkeypatch):
    """Completion should use public-only scope when non-admin context has teams=None."""
    monkeypatch.setattr(tr, "_check_streamable_permission", AsyncMock(return_value=True))
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=("server-1", {}, {"email": "viewer@example.com", "teams": None, "is_admin": False, "is_authenticated": True})),
    )

    mock_result = {"completion": {"values": ["public"], "total": 1, "hasMore": False}}
    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value=mock_result)

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        result = await complete(ref, argument)
        assert isinstance(result, mcp_types.CompleteResult)
        assert result.completion.values == ["public"]
        assert mock_cs.handle_completion.await_args.kwargs["user_email"] == "viewer@example.com"
        assert mock_cs.handle_completion.await_args.kwargs["token_teams"] == []
        assert mock_cs.handle_completion.await_args.kwargs["server_id"] == "server-1"


@pytest.mark.asyncio
async def test_complete_preserves_admin_bypass_for_null_teams_context(monkeypatch):
    """Admin completion with explicit teams=None keeps unrestricted bypass semantics."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=("server-1", {}, {"email": "admin@example.com", "teams": None, "is_admin": True, "is_authenticated": True})),
    )

    mock_result = {"completion": {"values": ["all"], "total": 1, "hasMore": False}}
    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value=mock_result)

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        result = await complete(ref, argument)
        assert isinstance(result, mcp_types.CompleteResult)
        assert result.completion.values == ["all"]
        assert mock_cs.handle_completion.await_args.kwargs["user_email"] == "admin@example.com"
        assert mock_cs.handle_completion.await_args.kwargs["token_teams"] is None


@pytest.mark.asyncio
async def test_complete_preserves_explicit_team_scope(monkeypatch):
    """Completion should preserve explicit token team scope from user context."""
    monkeypatch.setattr(tr, "_check_streamable_permission", AsyncMock(return_value=True))
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=("server-1", {}, {"email": "member@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True})),
    )

    mock_result = {"completion": {"values": ["team"], "total": 1, "hasMore": False}}
    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value=mock_result)

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        result = await complete(ref, argument)
        assert isinstance(result, mcp_types.CompleteResult)
        assert result.completion.values == ["team"]
        assert mock_cs.handle_completion.await_args.kwargs["user_email"] == "member@example.com"
        assert mock_cs.handle_completion.await_args.kwargs["token_teams"] == ["team-1"]


@pytest.mark.asyncio
async def test_complete_nested_completion(monkeypatch):
    """Test complete handles nested completion result (line 1200-1202)."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    # Create a deeply nested result: result.completion.completion
    inner_completion = mcp_types.Completion(values=["nested_val"], total=1, hasMore=False)
    mid_result = MagicMock()
    mid_result.completion = inner_completion
    outer_result = MagicMock()
    outer_result.completion = mid_result

    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value=outer_result)

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        result = await complete(ref, argument)
        assert isinstance(result, mcp_types.CompleteResult)


@pytest.mark.asyncio
async def test_complete_completion_is_dict(monkeypatch):
    """Test complete handles when result.completion is a dict (line 1196-1197)."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    outer_result = MagicMock()
    outer_result.completion = {"values": ["dict_val"], "total": 1, "hasMore": False}

    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value=outer_result)

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        result = await complete(ref, argument)
        assert isinstance(result, mcp_types.CompleteResult)
        assert result.completion.values == ["dict_val"]


@pytest.mark.asyncio
async def test_complete_already_completion_type(monkeypatch):
    """Test complete returns result directly when it is already types.Completion (line 1213-1214)."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    direct_result = mcp_types.Completion(values=["direct"], total=1, hasMore=False)

    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value=direct_result)

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        result = await complete(ref, argument)
        assert isinstance(result, mcp_types.CompleteResult)
        assert result.completion.values == ["direct"]


@pytest.mark.asyncio
async def test_complete_completion_obj_is_completion_type(monkeypatch):
    """Test complete handles result.completion being types.Completion (line 1205-1206)."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    completion_obj = mcp_types.Completion(values=["comp_val"], total=1, hasMore=False)
    outer_result = MagicMock()
    outer_result.completion = completion_obj
    # Make sure isinstance checks work - MagicMock won't pass isinstance(result, types.Completion)
    # so result must not be Completion type itself

    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value=outer_result)

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        result = await complete(ref, argument)
        assert isinstance(result, mcp_types.CompleteResult)
        assert result.completion.values == ["comp_val"]


@pytest.mark.asyncio
async def test_complete_pydantic_model_completion(monkeypatch):
    """Test complete handles result.completion being a Pydantic model with model_dump (line 1209-1210)."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    # Create a mock completion object that has model_dump but is not types.Completion
    mock_completion = MagicMock()
    mock_completion.model_dump.return_value = {"values": ["pydantic_val"], "total": 1, "hasMore": False}
    # Ensure isinstance checks fail for dict and types.Completion
    mock_completion.__class__ = type("CustomCompletion", (), {})
    # Must not have .completion attribute to not trigger nested check
    del mock_completion.completion

    outer_result = MagicMock()
    outer_result.completion = mock_completion

    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value=outer_result)

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        result = await complete(ref, argument)
        assert isinstance(result, mcp_types.CompleteResult)
        assert result.completion.values == ["pydantic_val"]


@pytest.mark.asyncio
async def test_complete_completion_obj_without_model_dump_falls_back(monkeypatch):
    """Test complete falls back to empty Completion when result.completion is an unhandled type (line 1209->1213)."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    outer_result = MagicMock()
    outer_result.completion = "weird"  # not dict, not Completion, no model_dump

    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value=outer_result)

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        result = await complete(ref, argument)
        assert isinstance(result, mcp_types.CompleteResult)
        assert result.completion.values == []
        assert result.completion.total == 0


@pytest.mark.asyncio
async def test_complete_fallback_empty(monkeypatch):
    """Test complete returns empty Completion on unhandled result type (line 1217)."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    # Return something that doesn't match any known pattern
    weird_result = 42  # integer - no .completion, not dict, not Completion

    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(return_value=weird_result)

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        result = await complete(ref, argument)
        assert isinstance(result, mcp_types.CompleteResult)
        assert result.completion.values == []
        assert result.completion.total == 0


@pytest.mark.asyncio
async def test_complete_exception(monkeypatch):
    """Test complete returns empty Completion on exception (line 1219-1221)."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    @asynccontextmanager
    async def failing_get_db():
        raise Exception("db fail!")
        yield  # pragma: no cover

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", failing_get_db)

    ref = mcp_types.PromptReference(type="ref/prompt", name="test")
    argument = MagicMock()
    argument.model_dump.return_value = {"name": "arg", "value": "v"}

    result = await complete(ref, argument)
    assert isinstance(result, mcp_types.CompleteResult)
    assert result.completion.values == []
    assert result.completion.total == 0


@pytest.mark.asyncio
async def test_complete_raises_mcperror_instead_of_swallowing_completion_error(monkeypatch):
    """complete() surfaces a CompletionError as an MCPError instead of a fail-open empty result (#6629).

    Before #6629 this path swallowed every exception, including a
    CompletionError, into a *successful* empty CompleteResult (spec §8.5) —
    a federated-forwarding failure was invisible to the client. This is a
    deliberate, visible behavior change: a completion failure now surfaces
    as a proper JSON-RPC error carrying the upstream-derived code.
    """
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcp.shared.exceptions import MCPError
    from mcpgateway.services.completion_service import CompletionInternalError
    from mcpgateway.transports.streamablehttp_transport import complete

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    with patch("mcpgateway.transports.streamablehttp_transport.completion_service") as mock_cs:
        mock_cs.handle_completion = AsyncMock(side_effect=CompletionInternalError("boom"))

        ref = mcp_types.PromptReference(type="ref/prompt", name="test")
        argument = MagicMock()
        argument.model_dump.return_value = {"name": "arg", "value": "v"}

        with pytest.raises(MCPError) as exc_info:
            await complete(ref, argument)

    assert exc_info.value.error.code == -32603
    assert "boom" in exc_info.value.error.message


# ---------------------------------------------------------------------------
# _get_oauth_experimental_config (Lines 1740-1750)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_auth_proxy_user_when_client_auth_disabled(monkeypatch):
    """Proxy user with valid DB record authenticates and gets DB-backed team/admin context."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_client_auth_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth_dangerously", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.proxy_user_header", "x-forwarded-user")

    scope = _make_scope(
        "/servers/1/mcp",
        headers=[
            (b"x-forwarded-user", b"proxy_user@example.com"),
        ],
    )
    sent = []

    async def send(msg):
        sent.append(msg)

    mock_user = Mock()
    mock_user.is_admin = False
    mock_user.is_active = True
    mock_user.email = "proxy_user@example.com"

    with (
        patch("mcpgateway.db.get_db") as mock_get_db,
        patch("mcpgateway.services.email_auth_service.EmailAuthService") as mock_auth_service,
        patch("mcpgateway.auth._resolve_teams_from_db", new_callable=AsyncMock) as mock_resolve_teams,
    ):
        mock_get_db.return_value = iter([Mock()])
        mock_auth_service.return_value.get_user_by_email = AsyncMock(return_value=mock_user)
        mock_resolve_teams.return_value = []

        result = await streamable_http_auth(scope, None, send)

    assert result is True
    assert sent == []  # No 401 sent

    user_ctx = tr.user_context_var.get()
    assert user_ctx["email"] == "proxy_user@example.com"
    assert user_ctx["teams"] == []
    assert user_ctx["is_authenticated"] is True
    assert user_ctx["is_admin"] is False


# ---------------------------------------------------------------------------
# streamable_http_auth: proxy trust takes precedence over Bearer header
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_auth_proxy_user_with_bearer_header(monkeypatch):
    """Proxy auth takes precedence over Bearer when proxy trust is active; JWT is never attempted."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_client_auth_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth_dangerously", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.proxy_user_header", "x-forwarded-user")

    scope = _make_scope(
        "/servers/1/mcp",
        headers=[
            (b"authorization", b"Bearer bad-token"),
            (b"x-forwarded-user", b"proxy_fallback@example.com"),
        ],
    )
    sent = []

    async def send(msg):
        sent.append(msg)

    mock_user = Mock()
    mock_user.is_admin = False
    mock_user.is_active = True
    mock_user.email = "proxy_fallback@example.com"

    with (
        patch("mcpgateway.db.get_db") as mock_get_db,
        patch("mcpgateway.services.email_auth_service.EmailAuthService") as mock_auth_service,
        patch("mcpgateway.auth._resolve_teams_from_db", new_callable=AsyncMock) as mock_resolve_teams,
    ):
        mock_get_db.return_value = iter([Mock()])
        mock_auth_service.return_value.get_user_by_email = AsyncMock(return_value=mock_user)
        mock_resolve_teams.return_value = []

        result = await streamable_http_auth(scope, None, send)

    assert result is True
    assert sent == []

    user_ctx = tr.user_context_var.get()
    assert user_ctx["email"] == "proxy_fallback@example.com"
    assert user_ctx["teams"] == []
    assert user_ctx["is_admin"] is False


# ---------------------------------------------------------------------------
# Proxy auth: disabled user rejected via _set_proxy_user_context (line 4567, 4727)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_auth_proxy_rejects_disabled_user(monkeypatch):
    """Disabled user gets 401 'Account disabled' through proxy auth (lines 4567, 4727)."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_client_auth_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth_dangerously", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.proxy_user_header", "x-forwarded-user")

    scope = _make_scope(
        "/servers/1/mcp",
        headers=[
            (b"x-forwarded-user", b"disabled@example.com"),
        ],
    )
    sent = []

    async def send(msg):
        sent.append(msg)

    mock_user = Mock()
    mock_user.is_admin = True
    mock_user.is_active = False
    mock_user.email = "disabled@example.com"

    with patch("mcpgateway.db.get_db") as mock_get_db, patch("mcpgateway.services.email_auth_service.EmailAuthService") as mock_auth_service:
        mock_get_db.return_value = iter([Mock()])
        mock_auth_service.return_value.get_user_by_email = AsyncMock(return_value=mock_user)

        result = await streamable_http_auth(scope, None, send)

    assert result is False
    starts = [m for m in sent if m.get("type") == "http.response.start"]
    assert starts and starts[0]["status"] == 401
    bodies = [m for m in sent if m.get("type") == "http.response.body"]
    assert bodies and b"Account disabled" in bodies[0]["body"]


# ---------------------------------------------------------------------------
# Proxy auth: admin bypass when user not in DB (lines 4572-4575)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_auth_proxy_admin_bypass_no_db_record(monkeypatch):
    """Platform admin email gets admin bypass when not in DB and require_user_in_db=False (lines 4572-4575)."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_client_auth_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth_dangerously", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.proxy_user_header", "x-forwarded-user")
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.require_user_in_db", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.platform_admin_email", "admin@example.com")

    scope = _make_scope(
        "/servers/1/mcp",
        headers=[
            (b"x-forwarded-user", b"admin@example.com"),
        ],
    )
    sent = []

    async def send(msg):
        sent.append(msg)

    with patch("mcpgateway.db.get_db") as mock_get_db, patch("mcpgateway.services.email_auth_service.EmailAuthService") as mock_auth_service:
        mock_get_db.return_value = iter([Mock()])
        mock_auth_service.return_value.get_user_by_email = AsyncMock(return_value=None)

        result = await streamable_http_auth(scope, None, send)

    assert result is True
    assert sent == []

    user_ctx = tr.user_context_var.get()
    assert user_ctx["email"] == "admin@example.com"
    assert user_ctx["teams"] is None
    assert user_ctx["is_admin"] is True
    assert user_ctx["auth_method"] == "proxy"
    assert "exp" not in user_ctx


# ---------------------------------------------------------------------------
# Proxy auth: unknown user rejected (line 4577, 4727)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_auth_proxy_rejects_unknown_user(monkeypatch):
    """Unknown user (not in DB, not platform admin) gets 401 'User not found' (lines 4577, 4727)."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_client_auth_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth_dangerously", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.proxy_user_header", "x-forwarded-user")
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.require_user_in_db", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.platform_admin_email", "admin@example.com")

    scope = _make_scope(
        "/servers/1/mcp",
        headers=[
            (b"x-forwarded-user", b"unknown@example.com"),
        ],
    )
    sent = []

    async def send(msg):
        sent.append(msg)

    with patch("mcpgateway.db.get_db") as mock_get_db, patch("mcpgateway.services.email_auth_service.EmailAuthService") as mock_auth_service:
        mock_get_db.return_value = iter([Mock()])
        mock_auth_service.return_value.get_user_by_email = AsyncMock(return_value=None)

        result = await streamable_http_auth(scope, None, send)

    assert result is False
    starts = [m for m in sent if m.get("type") == "http.response.start"]
    assert starts and starts[0]["status"] == 401
    bodies = [m for m in sent if m.get("type") == "http.response.body"]
    assert bodies and b"User not found in database" in bodies[0]["body"]


@pytest.mark.asyncio
async def test_streamable_http_auth_proxy_user_context_on_valid_jwt(monkeypatch):
    """Proxy auth takes precedence even when a valid JWT Bearer header is present."""

    async def fake_verify(token):
        # Return something that is truthy but not a dict
        return "string_payload"

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_client_auth_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth_dangerously", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.proxy_user_header", "x-forwarded-user")

    scope = _make_scope(
        "/servers/1/mcp",
        headers=[
            (b"authorization", b"Bearer valid-token"),
            (b"x-forwarded-user", b"proxy_user@example.com"),
        ],
    )
    sent = []

    async def send(msg):
        sent.append(msg)

    mock_user = Mock()
    mock_user.is_admin = False
    mock_user.is_active = True
    mock_user.email = "proxy_user@example.com"

    with (
        patch("mcpgateway.db.get_db") as mock_get_db,
        patch("mcpgateway.services.email_auth_service.EmailAuthService") as mock_auth_service,
        patch("mcpgateway.auth._resolve_teams_from_db", new_callable=AsyncMock) as mock_resolve_teams,
    ):
        mock_get_db.return_value = iter([Mock()])
        mock_auth_service.return_value.get_user_by_email = AsyncMock(return_value=mock_user)
        mock_resolve_teams.return_value = []

        result = await streamable_http_auth(scope, None, send)

    assert result is True

    user_ctx = tr.user_context_var.get()
    assert user_ctx["email"] == "proxy_user@example.com"


# ---------------------------------------------------------------------------
# streamable_http_auth: positive team membership cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_auth_caches_positive_team_membership(monkeypatch):
    """Test auth caches positive team membership after DB check (line 1844)."""
    # Standard
    from unittest.mock import MagicMock, patch

    async def fake_verify(token):
        return {
            "sub": "valid_user@example.com",
            "teams": ["team_a"],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    # Mock auth_cache to return None (cache miss) so we go to DB
    mock_auth_cache = MagicMock()
    mock_auth_cache.get_team_membership_valid_sync.return_value = None
    mock_auth_cache.set_team_membership_valid_sync = MagicMock()

    # Mock DB to return the same teams (user IS a member)
    mock_db = MagicMock()
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = ["team_a"]  # User IS a member of team_a
    mock_execute = MagicMock()
    mock_execute.scalars.return_value = mock_scalars
    mock_db.execute.return_value = mock_execute

    mock_session_local = MagicMock()
    mock_session_local.return_value.__enter__ = MagicMock(return_value=mock_db)
    mock_session_local.return_value.__exit__ = MagicMock(return_value=False)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch("mcpgateway.cache.auth_cache.get_auth_cache", return_value=mock_auth_cache),
        patch("mcpgateway.auth.SessionLocal", mock_session_local),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is True
    assert sent == []

    # Should have cached the positive result (line 1844)
    mock_auth_cache.set_team_membership_valid_sync.assert_called_once_with("valid_user@example.com", ["team_a"], True)


# ---------------------------------------------------------------------------
# streamable_http_auth: rollback exception in finally (Lines 1850-1851)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_auth_db_context_manager(monkeypatch):
    """Test auth uses SQLAlchemy context manager for DB lifecycle."""
    # Standard
    from unittest.mock import MagicMock, patch

    async def fake_verify(token):
        return {
            "sub": "user@example.com",
            "teams": ["team_a"],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    mock_auth_cache = MagicMock()
    mock_auth_cache.get_team_membership_valid_sync.return_value = None
    mock_auth_cache.set_team_membership_valid_sync = MagicMock()

    mock_db = MagicMock()
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = ["team_a"]
    mock_execute = MagicMock()
    mock_execute.scalars.return_value = mock_scalars
    mock_db.execute.return_value = mock_execute

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    mock_session_local = MagicMock()
    mock_session_local.return_value.__enter__ = MagicMock(return_value=mock_db)
    mock_session_local.return_value.__exit__ = MagicMock(return_value=False)

    with (
        patch("mcpgateway.cache.auth_cache.get_auth_cache", return_value=mock_auth_cache),
        patch("mcpgateway.auth.SessionLocal", mock_session_local),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is True
    assert sent == []
    # Context manager handles close
    mock_session_local.return_value.__exit__.assert_called_once()


# ---------------------------------------------------------------------------
# call_tool: structured content from model_dump fallback (Lines 737-738, 744-745)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_structured_content_getattr_exception(monkeypatch):
    """Test call_tool handles getattr exception for structured_content (lines 737-738)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    mock_db = MagicMock()

    # Use a custom class where structured_content property raises a non-AttributeError
    class BadResult:
        def __init__(self):
            self.content = []

        @property
        def structured_content(self):
            raise RuntimeError("getattr fails")

        def model_dump(self, by_alias=True):
            return {}

    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "hello"
    mock_content.annotations = None
    mock_content.meta = None

    bad_result = BadResult()
    bad_result.content = [mock_content]

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=bad_result))

    result = await call_tool("mytool", {})
    assert isinstance(result, list)
    assert len(result) == 1


@pytest.mark.asyncio
async def test_call_tool_structured_content_model_dump_exception(monkeypatch):
    """Test call_tool handles model_dump exception for structuredContent (lines 744-745)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "hello"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None  # First check returns None
    mock_result.model_dump = MagicMock(side_effect=Exception("dump fail"))

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("mytool", {})
    assert isinstance(result, list)
    assert len(result) == 1


# ---------------------------------------------------------------------------
# call_tool: _convert_meta with model_dump (Lines 675-677)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_meta_with_model_dump(monkeypatch):
    """Test call_tool converts meta with model_dump (lines 675-677)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "hello"
    mock_content.annotations = None
    # Create a meta object with model_dump (like a Pydantic model)
    mock_meta = MagicMock()
    mock_meta.model_dump = MagicMock(return_value={"key": "value"})
    # Make isinstance(mock_meta, dict) return False
    mock_content.meta = mock_meta
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("mytool", {})
    assert isinstance(result, list)
    assert len(result) == 1


# ---------------------------------------------------------------------------
# call_tool: annotations not convertible (Line 660)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_annotations_not_convertible(monkeypatch):
    """Test call_tool handles annotations that are not dict, None, or model_dump (line 660)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "hello"
    # An annotation object that is not dict, not None, has no model_dump
    ann = MagicMock(spec=[])  # Empty spec, no model_dump
    mock_content.annotations = ann
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("mytool", {})
    assert isinstance(result, list)
    assert len(result) == 1
    # annotations should be None since the object couldn't be converted
    assert result[0].annotations is None


# ---------------------------------------------------------------------------
# read_resource: _meta extraction (Lines 1030-1031)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_resource_non_admin_no_teams(monkeypatch):
    """Test read_resource non-admin with teams=None gets public-only (line 1023)."""
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import read_resource, resource_service, user_context_var

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_result.text = "public content"
    mock_result.blob = None

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_read_resource(db, resource_uri, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "read_resource", mock_read_resource)

    user_token = user_context_var.set({"email": "user@test.com", "teams": None, "is_admin": False})
    try:
        test_uri = AnyUrl("file:///public.txt")
        result = await read_resource(test_uri)
        assert _read_content(result) == "public content"
        assert captured_kwargs["token_teams"] == []  # public-only
    finally:
        user_context_var.reset(user_token)


# ---------------------------------------------------------------------------
# Proxy auth: no proxy user with client auth disabled (Line 1740->1753)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_auth_no_proxy_user_when_client_auth_disabled(monkeypatch):
    """Test auth continues to JWT flow when client auth disabled but no proxy user header (line 1740->1753)."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_client_auth_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth_dangerously", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.proxy_user_header", "x-forwarded-user")
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)
    # Stub out per-server OAuth check — this test validates proxy-user plumbing, not OAuth
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", AsyncMock(return_value=None))

    # No proxy user header, no authorization - falls through to permissive mode
    scope = _make_scope("/servers/1/mcp")
    sent = []

    async def send(msg):
        sent.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is True  # Permissive mode allows
    assert sent == []


# ---------------------------------------------------------------------------
# get_prompt: _meta extraction from request context (Lines 906-907)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_prompt_with_meta_from_request_context(monkeypatch):
    """Test get_prompt extracts _meta from request context (lines 906-907)."""
    # Third-Party
    from mcp_types import PromptMessage, TextContent

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt, mcp_app, prompt_service, types, user_context_var

    mock_db = MagicMock()
    mock_message = PromptMessage(role="user", content=TextContent(type="text", text="test"))
    mock_result = MagicMock()
    mock_result.messages = [mock_message]
    mock_result.description = "desc"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_get_prompt(db, prompt_id, arguments=None, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "get_prompt", mock_get_prompt)

    # Mock request_context to have meta
    mock_ctx = MagicMock()
    mock_meta = MagicMock()
    mock_meta.model_dump.return_value = {"progressToken": "tok123"}
    mock_ctx.meta = mock_meta
    type(mcp_app).request_context = property(lambda self: mock_ctx)

    user_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})
    try:
        result = await get_prompt("test_prompt")
        assert isinstance(result, types.GetPromptResult)
        assert captured_kwargs["_meta_data"] == {"progressToken": "tok123"}
    finally:
        user_context_var.reset(user_token)
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))


@pytest.mark.asyncio
async def test_get_prompt_with_request_context_no_meta(monkeypatch):
    """Test get_prompt handles an active request context without meta (line 906->912)."""
    # Third-Party
    from mcp_types import PromptMessage, TextContent

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt, mcp_app, prompt_service, user_context_var

    mock_db = MagicMock()
    mock_message = PromptMessage(role="user", content=TextContent(type="text", text="test"))
    mock_result = MagicMock()
    mock_result.messages = [mock_message]
    mock_result.description = "desc"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_get_prompt(db, prompt_id, arguments=None, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "get_prompt", mock_get_prompt)

    mock_ctx = MagicMock()
    mock_ctx.meta = None
    type(mcp_app).request_context = property(lambda self: mock_ctx)

    user_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})
    try:
        await get_prompt("test_prompt")
        assert captured_kwargs["_meta_data"] is None
    finally:
        user_context_var.reset(user_token)
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))


# ---------------------------------------------------------------------------
# read_resource: _meta extraction from request context (Lines 1030-1031)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_resource_with_meta_from_request_context(monkeypatch):
    """Test read_resource extracts _meta from request context (lines 1030-1031)."""
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import mcp_app, read_resource, resource_service, user_context_var

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_result.text = "resource content"
    mock_result.blob = None

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_read_resource(db, resource_uri, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "read_resource", mock_read_resource)

    # Mock request_context to have meta
    mock_ctx = MagicMock()
    mock_meta = MagicMock()
    mock_meta.model_dump.return_value = {"progressToken": "tok456"}
    mock_ctx.meta = mock_meta
    type(mcp_app).request_context = property(lambda self: mock_ctx)

    user_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})
    try:
        test_uri = AnyUrl("file:///test.txt")
        result = await read_resource(test_uri)
        assert _read_content(result) == "resource content"
        assert captured_kwargs["meta_data"] == {"progressToken": "tok456"}
    finally:
        user_context_var.reset(user_token)
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))


@pytest.mark.asyncio
async def test_read_resource_passes_modern_progress_relay(monkeypatch):
    """The read_resource handler hands the modern-only progress relay to the service."""
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports import streamablehttp_transport as tr

    mock_result = MagicMock()
    mock_result.text = "resource content"
    mock_result.blob = None

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    captured_kwargs = {}

    async def mock_read_resource(db, resource_uri, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    relay = MagicMock(drain=AsyncMock())
    relay_calls = []

    def fake_relay(**kwargs):
        relay_calls.append(kwargs)
        return relay

    monkeypatch.setattr(tr, "get_db", fake_get_db)
    monkeypatch.setattr(tr.resource_service, "read_resource", mock_read_resource)
    monkeypatch.setattr(tr, "_downstream_progress_relay", fake_relay)

    user_token = tr.user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})
    try:
        await tr.read_resource(AnyUrl("file:///test.txt"))
    finally:
        tr.user_context_var.reset(user_token)

    assert captured_kwargs["progress_callback"] is relay
    assert relay_calls == [{}]
    relay.drain.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_read_resource_with_request_context_no_meta(monkeypatch):
    """Test read_resource handles an active request context without meta (line 1030->1036)."""
    # Third-Party
    from pydantic import AnyUrl

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import mcp_app, read_resource, resource_service, user_context_var

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_result.text = "resource content"
    mock_result.blob = None

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_read_resource(db, resource_uri, **kwargs):
        captured_kwargs.update(kwargs)
        return mock_result

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "read_resource", mock_read_resource)

    mock_ctx = MagicMock()
    mock_ctx.meta = None
    type(mcp_app).request_context = property(lambda self: mock_ctx)

    user_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})
    try:
        test_uri = AnyUrl("file:///test.txt")
        await read_resource(test_uri)
        assert captured_kwargs["meta_data"] is None
    finally:
        user_context_var.reset(user_token)
        type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError))


# ---------------------------------------------------------------------------
# _convert_meta: model_dump return path (Line 677)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# list_tools: team-scoped user (Line 791->794 - token_teams is NOT None)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_tools_team_scoped_user(monkeypatch):
    """Test list_tools with team-scoped user context (token_teams not None) (line 791->794)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_tools, server_id_var, tool_service, user_context_var

    mock_db = MagicMock()
    mock_tool = MagicMock()
    mock_tool.name = "team_tool"
    mock_tool.title = None
    mock_tool.description = "team tool desc"
    mock_tool.input_schema = {"type": "object"}
    mock_tool.output_schema = None
    mock_tool.annotations = {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_list_tools(db, include_inactive=False, limit=0, **kwargs):
        captured_kwargs.update(kwargs)
        return ([mock_tool], None)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "list_tools", mock_list_tools)

    server_token = server_id_var.set(None)
    user_token = user_context_var.set({"email": "user@test.com", "teams": ["team-1"], "is_admin": False})
    try:
        result = await list_tools()
        assert len(result) == 1
        assert captured_kwargs["token_teams"] == ["team-1"]
    finally:
        server_id_var.reset(server_token)
        user_context_var.reset(user_token)


# ---------------------------------------------------------------------------
# list_prompts: team-scoped user (Line 843->846)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_prompts_team_scoped_user(monkeypatch):
    """Test list_prompts with team-scoped user (token_teams not None) (line 843->846)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_prompts, prompt_service, server_id_var, user_context_var

    mock_db = MagicMock()
    mock_prompt = MagicMock()
    mock_prompt.name = "team_prompt"
    mock_prompt.title = None
    mock_prompt.description = "team prompt desc"
    mock_prompt.arguments = []

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_list_prompts(db, include_inactive=False, limit=0, **kwargs):
        captured_kwargs.update(kwargs)
        return ([mock_prompt], None)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(prompt_service, "list_prompts", mock_list_prompts)

    server_token = server_id_var.set(None)
    user_token = user_context_var.set({"email": "user@test.com", "teams": ["team-1"], "is_admin": False})
    try:
        result = await list_prompts()
        assert len(result) == 1
        assert captured_kwargs["token_teams"] == ["team-1"]
    finally:
        server_id_var.reset(server_token)
        user_context_var.reset(user_token)


# ---------------------------------------------------------------------------
# list_resources: team-scoped user (Line 968->971)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_resources_team_scoped_user(monkeypatch):
    """Test list_resources with team-scoped user (token_teams not None) (line 968->971)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resources, resource_service, server_id_var, user_context_var

    mock_db = MagicMock()
    mock_resource = MagicMock()
    mock_resource.uri = "file:///team.txt"
    mock_resource.name = "team resource"
    mock_resource.title = None
    mock_resource.description = "team desc"
    mock_resource.mime_type = "text/plain"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    captured_kwargs = {}

    async def mock_list_resources(db, include_inactive=False, limit=0, **kwargs):
        captured_kwargs.update(kwargs)
        return ([mock_resource], None)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(resource_service, "list_resources", mock_list_resources)

    server_token = server_id_var.set(None)
    user_token = user_context_var.set({"email": "user@test.com", "teams": ["team-1"], "is_admin": False})
    try:
        result = await list_resources()
        assert len(result) == 1
        assert captured_kwargs["token_teams"] == ["team-1"]
    finally:
        server_id_var.reset(server_token)
        user_context_var.reset(user_token)


@pytest.mark.asyncio
async def test_call_tool_meta_not_convertible(monkeypatch):
    """Test _convert_meta returns None when meta is not dict, None, or has model_dump (line 677)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "hello"
    mock_content.annotations = None
    # Meta is not dict, not None, and has no model_dump
    meta_obj = MagicMock(spec=[])  # Empty spec - no model_dump
    mock_content.meta = meta_obj
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("mytool", {})
    assert isinstance(result, list)
    assert len(result) == 1


# ---------------------------------------------------------------------------
# ASGI helpers for handle_streamable_http tests
# ---------------------------------------------------------------------------


def _make_receive(body_bytes: bytes):
    """Return an async receive callable yielding a single http.request message."""
    called = False

    async def receive():
        nonlocal called
        if not called:
            called = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return {"type": "http.disconnect"}

    return receive


def _make_receive_disconnect():
    """Return an async receive callable yielding http.disconnect immediately."""

    async def receive():
        return {"type": "http.disconnect"}

    return receive


def _make_receive_sequence(messages):
    """Return an async receive callable yielding a fixed sequence then disconnect."""
    idx = 0

    async def receive():
        nonlocal idx
        if idx < len(messages):
            msg = messages[idx]
            idx += 1
            return msg
        return {"type": "http.disconnect"}

    return receive


def _make_send_collector():
    """Return (send_fn, messages_list) for capturing ASGI send calls."""
    messages = []

    async def send(msg):
        messages.append(msg)

    return send, messages


# ---------------------------------------------------------------------------
# Group 1: call_tool session affinity (lines 546-623)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_session_affinity_forwarded_success(monkeypatch):
    """Test call_tool forwards to owner worker via session pool and returns unstructured content."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    # Set request headers with a session id
    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value={"result": {"content": [{"type": "text", "text": "forwarded result"}]}})
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value={"status": "active", "gateway": {"url": "http://gw:9000", "id": "g1", "transport": "streamablehttp"}})

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {"arg": "val"})
        assert isinstance(result, list)
        assert len(result) == 1
        assert isinstance(result[0], types.TextContent)
        assert result[0].text == "forwarded result"
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_forwarded_with_structured(monkeypatch):
    """Test call_tool returns tuple when forwarded response has structuredContent."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value={"result": {"content": [{"type": "text", "text": "r"}], "structuredContent": {"key": "val"}}})
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, tuple)
        assert result[1] == {"key": "val"}
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_forwarded_empty_dict_structured_content(monkeypatch):
    """Regression: empty-dict structuredContent must be preserved on the forwarded path.

    ``{}`` is falsy in Python. A plain ``if structured:`` gate drops it and
    returns a bare list, causing:
    ``RuntimeError: Tool has an output schema but did not return structured content``

    This test exercises the session-affinity (forwarded) branch of ``call_tool``
    where the response comes from ``pool.forward_request_to_owner`` as a raw
    JSON-RPC result dict containing ``structuredContent: {}``.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(
        return_value={"result": {"content": [{"type": "text", "text": "ok"}], "structuredContent": {}}}
    )
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, tuple), f"Expected tuple, got {type(result)}: {result!r}"
        unstructured, structured = result
        assert isinstance(unstructured, list)
        assert structured == {}
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_empty_dict_structured_content_is_error_path(monkeypatch):
    """Preserve empty structured content on forwarded error responses."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(
        return_value={
            "result": {
                "content": [{"type": "text", "text": "failed"}],
                "structuredContent": {},
                "isError": True,
            }
        }
    )
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, types.CallToolResult)
        assert result.is_error is True
        assert result.structured_content == {}
        assert result.content[0].text == "failed"
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_forwarded_preserves_is_error(monkeypatch):
    """Egress regression guard for #4202 — pooled/worker-forwarded branch.

    Issue: https://github.com/IBM/mcp-context-forge/issues/4202

    ``streamablehttp_transport.call_tool`` has two return sites that need
    identical #4202 treatment:

    1. The local branch (covered by
       ``test_call_tool_preserves_is_error_for_egress``), used in
       single-worker setups and when session affinity is not triggered.
    2. The session-affinity branch below, used when
       ``mcpgateway_session_affinity_enabled`` is true and the request
       carries a valid ``mcp-session-id`` header that resolves to another
       worker. In this branch the result comes from
       ``pool.forward_request_to_owner`` as a raw JSON-RPC ``result``
       dict (camelCase ``isError``, not Pydantic), so the code has to
       detect ``isError`` directly from that dict before wrapping.

    Without this guard a multi-worker deployment that happens to route an
    MCP error response through a forwarded worker would silently regress
    #4202 even while the local branch test passes. The review raised this
    as a P1 coverage gap
    (https://github.com/IBM/mcp-context-forge/pull/4204 review comments).

    MCP spec references:
    - 2025-11-25 "Error Handling" — isError responses must bypass
      outputSchema validation.
    - 2025-11-25 "Output Schema" — only governs success responses.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(
        return_value={
            "result": {
                "content": [{"type": "text", "text": "You cannot send more than 200 points"}],
                "isError": True,
            }
        }
    )
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, types.CallToolResult)
        assert result.is_error is True
        assert result.structured_content is None
        assert result.content[0].text == "You cannot send more than 200 points"
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_forwarded_error(monkeypatch):
    """Test call_tool raises when forwarded response contains an error."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value={"error": {"message": "remote error"}})
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            # Should raise because the forwarded response has error
            # But the exception is caught and re-raised by the outer try in call_tool
            with pytest.raises(Exception, match="remote error"):
                await call_tool("my_tool", {})
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_rehydrate_image(monkeypatch):
    """Test _rehydrate_content_items converts image items."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (
        call_tool,
        request_headers_var,
        types,
        user_context_var,
    )

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value={"result": {"content": [{"type": "image", "data": "abc", "mimeType": "image/png"}]}})
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result[0], types.ImageContent)
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_rehydrate_audio(monkeypatch):
    """Test _rehydrate_content_items converts audio items."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (
        call_tool,
        request_headers_var,
        types,
        user_context_var,
    )

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value={"result": {"content": [{"type": "audio", "data": "aud", "mimeType": "audio/mp3"}]}})
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result[0], types.AudioContent)
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_rehydrate_unknown_and_invalid(monkeypatch):
    """Test _rehydrate_content_items handles unknown type and invalid (non-dict) items."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(
        return_value={
            "result": {
                "content": [
                    {"type": "unknown_type", "data": "x"},
                    "not_a_dict",  # invalid item - should be skipped
                ]
            }
        }
    )
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        # Unknown type is converted to TextContent, non-dict is skipped
        assert len(result) == 1
        assert isinstance(result[0], types.TextContent)
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_invalid_session_id_fallthrough(monkeypatch):
    """Test call_tool falls through to local execution when session ID is invalid."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, tool_service, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "invalid-id"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=False)

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "local result"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    try:
        with patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class):
            result = await call_tool("my_tool", {})
        assert isinstance(result, list)
        assert result[0].text == "local result"
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_pool_not_initialized(monkeypatch):
    """Test call_tool falls through when pool is not initialized (RuntimeError)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, tool_service, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "local fallback"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", side_effect=RuntimeError("not init")),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, list)
        assert result[0].text == "local fallback"
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_registration_failure(monkeypatch, caplog):
    """Test call_tool logs error when session mapping registration fails."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value={"result": {"content": [{"type": "text", "text": "ok"}]}})
    mock_pool.register_session_mapping = AsyncMock(side_effect=Exception("register fail"))

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value={"status": "active", "gateway": {"url": "http://gw:9000", "id": "g1", "transport": "streamablehttp"}})

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
            caplog.at_level("ERROR"),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, list)
        assert "Failed to pre-register session mapping" in caplog.text
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_cached_gateway_missing(monkeypatch):
    """Session mapping pre-registration should be skipped when cached gateway info is missing (line 564->573)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value={"result": {"content": [{"type": "text", "text": "ok"}]}})
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value={"status": "active", "gateway": None})

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, list)
        assert isinstance(result[0], types.TextContent)
        mock_pool.register_session_mapping.assert_not_called()
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_cached_gateway_no_url(monkeypatch):
    """Session mapping pre-registration should be skipped when cached gateway URL is missing (line 568->573)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value={"result": {"content": [{"type": "text", "text": "ok"}]}})
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value={"status": "active", "gateway": {"url": None, "id": "g1", "transport": "streamablehttp"}})

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, list)
        assert isinstance(result[0], types.TextContent)
        mock_pool.register_session_mapping.assert_not_called()
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_forwarded_none_falls_back_local(monkeypatch):
    """When forwarding returns None, call_tool should fall back to local tool execution (line 577->625)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, tool_service, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value=None)
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "local fallback"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, list)
        assert result[0].text == "local fallback"
        assert isinstance(result[0], types.TextContent)
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_forwarded_non_list_content(monkeypatch):
    """_rehydrate_content_items should return [] when forwarded content is not a list (line 593)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(return_value={"result": {"content": {"type": "text", "text": "not-a-list"}}})
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert result == []
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_session_affinity_rehydrate_resource_types_fallback(monkeypatch):
    """Invalid resource_link/resource payloads should fall back to TextContent (lines 607, 609, 612-613)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, types, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(
        return_value={
            "result": {
                "content": [
                    {"type": "resource_link"},  # missing required fields -> validation error
                    {"type": "resource"},  # missing required fields -> validation error
                ]
            }
        }
    )
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert len(result) == 2
        assert all(isinstance(item, types.TextContent) for item in result)
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


# ---------------------------------------------------------------------------
# Group 2: SessionManagerWrapper Redis init (line 1259)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_manager_wrapper_redis_event_store(monkeypatch):
    """Test SessionManagerWrapper uses RedisEventStore when redis is configured and stateful."""

    captured_config = {}

    def capture_manager(**kwargs):
        captured_config.update(kwargs)
        dummy = MagicMock()
        dummy.run = MagicMock(return_value=asynccontextmanager(lambda: (yield dummy))())
        return dummy

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.json_response_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "redis")
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.redis_url", "redis://localhost:6379")
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.streamable_http_max_events_per_stream", 50)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.streamable_http_event_ttl", 1800)
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", capture_manager)

    SessionManagerWrapper()

    assert captured_config["stateless"] is False
    assert captured_config["event_store"] is not None
    # First-Party
    from mcpgateway.transports.redis_event_store import RedisEventStore

    assert isinstance(captured_config["event_store"], RedisEventStore)


@pytest.mark.asyncio
async def test_session_manager_wrapper_uses_redis_event_store(monkeypatch):
    """SessionManagerWrapper should use RedisEventStore for stateful redis deployments."""

    captured_config = {}

    def capture_manager(**kwargs):
        captured_config.update(kwargs)
        dummy = MagicMock()
        dummy.run = MagicMock(return_value=asynccontextmanager(lambda: (yield dummy))())
        return dummy

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.json_response_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "redis")
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.redis_url", "redis://localhost:6379/0")
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", capture_manager)

    SessionManagerWrapper()

    # First-Party
    from mcpgateway.transports.redis_event_store import RedisEventStore

    assert isinstance(captured_config["event_store"], RedisEventStore)


# ---------------------------------------------------------------------------
# Group 3: Header parsing edge cases (lines 1344-1348)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_streamable_http_non_tuple_header_skipped(monkeypatch):
    """Test handle_streamable_http skips non-tuple header items (line 1344)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    # POST so the request bypasses the GET 405 guard (#4205) and actually
    # exercises the malformed-header branch this test targets.
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "modified_path": "/mcp",
        "query_string": b"",
        "headers": [
            "not_a_tuple",  # Should be skipped
            (b"content-type", b"application/json"),
        ],
    }
    await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    await wrapper.shutdown()
    # 200 from the SDK confirms we reached handle_request (i.e. got past the
    # header-parsing loop without raising on the malformed entry).
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 200


@pytest.mark.asyncio
async def test_handle_streamable_http_non_bytes_header_skipped(monkeypatch):
    """Test handle_streamable_http skips headers with non-bytes key/value (line 1347)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    # POST so the request bypasses the GET 405 guard (#4205) and actually
    # exercises the non-bytes-header branch this test targets.
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "modified_path": "/mcp",
        "query_string": b"",
        "headers": [
            ("string_key", "string_value"),  # Non-bytes - should be skipped
            (b"content-type", b"application/json"),
        ],
    }
    await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    await wrapper.shutdown()
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 200


# ---------------------------------------------------------------------------
# Group 4: Session ID validation (lines 1367-1375)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_streamable_http_invalid_session_id_reset(monkeypatch):
    """Test handle_streamable_http resets invalid session ID to not-provided (line 1372-1373)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", False)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=False)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", headers=[(b"mcp-session-id", b"bad-id")])

    with patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class):
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)

    await wrapper.shutdown()
    assert any(m["type"] == "http.response.start" for m in messages)


@pytest.mark.asyncio
async def test_handle_streamable_http_session_validation_exception(monkeypatch):
    """Test handle_streamable_http handles exception during session validation (line 1374-1375)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", False)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", headers=[(b"mcp-session-id", b"some-id")])

    # Trigger the broad Exception handler by making session id validation raise
    with patch("mcpgateway.services.session_affinity.SessionAffinity.is_valid_mcp_session_id", side_effect=Exception("boom")):
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)

    await wrapper.shutdown()
    assert any(m["type"] == "http.response.start" for m in messages)


# ---------------------------------------------------------------------------
# Issue #4205: GET passive SSE stream 405 fallback
# ---------------------------------------------------------------------------


def _allow_header(start_message):
    """Return the Allow header value from an ASGI http.response.start message."""
    for k, v in start_message.get("headers", []):
        if k.lower() == b"allow":
            return v.decode("latin-1")
    return None


class _CountingSessionManager:
    """Test double for StreamableHTTPSessionManager that records whether it was called."""

    def __init__(self):
        self._server_instances = {}
        self.called = False

    @asynccontextmanager
    async def run(self):
        yield self

    async def handle_request(self, scope, receive, send_func):
        self.called = True
        await send_func({"type": "http.response.start", "status": 200, "headers": []})
        await send_func({"type": "http.response.body", "body": b"ok"})


@pytest.mark.asyncio
async def test_handle_streamable_http_get_returns_405_when_stateless(monkeypatch, caplog):
    """GET on /mcp 405s with branch-specific detail when stateful sessions are disabled (#4205).

    Also asserts the Prometheus counter ticks with the `stateful_disabled`
    outcome label and that the operator-facing WARNING log is emitted — if a
    future refactor deletes either, this test fails rather than silently
    dropping ops visibility on a deployment-config condition.
    """
    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", False)

    counter = tr.transport_get_rejected_counter.labels(outcome="stateful_disabled")
    before = counter._value.get()

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        await wrapper.handle_streamable_http(_make_scope("/mcp", method="GET"), _make_receive(b""), send)
    await wrapper.shutdown()

    assert not sdk.called
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 405
    assert _allow_header(starts[0]) == "POST, DELETE"
    body = next(m for m in messages if m["type"] == "http.response.body")
    assert b"Stateful sessions disabled" in body["body"]
    assert counter._value.get() == before + 1
    assert "stateful sessions disabled" in caplog.text


@pytest.mark.asyncio
async def test_handle_streamable_http_get_returns_405_when_no_session_id(monkeypatch, caplog):
    """GET on /mcp in stateful mode 405s when no Mcp-Session-Id is presented (#4205).

    Also asserts the Prometheus counter ticks with the `no_session_id` outcome
    label and that the DEBUG log (intentionally quieter than the stateful-
    disabled branch — this one fires on every strict-client probe) is emitted.
    """
    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    counter = tr.transport_get_rejected_counter.labels(outcome="no_session_id")
    before = counter._value.get()

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    with caplog.at_level("DEBUG", logger="mcpgateway.transports.streamablehttp_transport"):
        await wrapper.handle_streamable_http(_make_scope("/mcp", method="GET"), _make_receive(b""), send)
    await wrapper.shutdown()

    assert not sdk.called
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 405
    assert _allow_header(starts[0]) == "POST, DELETE"
    body = next(m for m in messages if m["type"] == "http.response.body")
    assert b"Mcp-Session-Id" in body["body"]
    assert counter._value.get() == before + 1
    assert "no session id presented" in caplog.text


@pytest.mark.asyncio
async def test_handle_streamable_http_unknown_method_without_session_returns_32601(monkeypatch):
    """Unknown JSON-RPC methods report -32601 before SDK missing-session validation."""
    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "definitely/not/a/real/method", "params": {}}).encode()

    await wrapper.handle_streamable_http(_make_scope("/mcp", method="POST"), _make_receive(body), send)
    await wrapper.shutdown()

    assert not sdk.called
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 200
    response_body = next(m for m in messages if m["type"] == "http.response.body")
    payload = json.loads(response_body["body"])
    assert payload["error"]["code"] == -32601
    assert payload["id"] == 1


@pytest.mark.asyncio
async def test_sessionless_legacy_listen_probe_still_method_not_found(monkeypatch):
    """A legacy session-less subscriptions/listen probe keeps today's -32601, not the SDK's missing-session -32600."""
    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "subscriptions/listen", "params": {"notifications": {"toolsListChanged": True}}}).encode()

    await wrapper.handle_streamable_http(_make_scope("/mcp", method="POST"), _make_receive(body), send)
    await wrapper.shutdown()

    assert not sdk.called
    response_body = next(m for m in messages if m["type"] == "http.response.body")
    payload = json.loads(response_body["body"])
    assert payload["error"]["code"] == -32601
    assert payload["id"] == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("header_name", [b"mcp-session-id", b"x-mcp-session-id"])
async def test_handle_streamable_http_get_returns_sse_with_session(monkeypatch, header_name):
    """GET on /mcp with a valid session opens the spec-defined SSE stream (ADR-052).

    The SDK session manager is NOT consulted — the GET stream is served by the
    gateway's own ``_handle_get_stream`` so server-initiated messages can be
    fanned out via the per-session event bus.
    """
    # Reset the event bus singleton so a clean in-memory backend is used.
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    # ADR-052 / fix #1: production main.lifespan always inits the affinity
    # singleton so the listener-claim dict is process-wide. The handler
    # now 503s if the singleton is missing — mirror lifespan in the test.
    init_session_affinity(enable_notifications=False)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(header_name, b"abc-123-valid-session"), (b"accept", b"text/event-stream")],
    )

    async def receive_with_disconnect():
        # Let the SSE handler start, then signal client disconnect so the
        # response generator unwinds cleanly.
        await asyncio.sleep(0.1)
        return {"type": "http.disconnect"}

    try:
        await asyncio.wait_for(
            wrapper.handle_streamable_http(scope, receive_with_disconnect, send),
            timeout=2.0,
        )
    except asyncio.TimeoutError:
        pass  # Acceptable — the heartbeat loop keeps the stream alive
    await wrapper.shutdown()
    await reset_server_event_bus()

    assert not sdk.called, "GET with session must NOT route to the SDK manager"
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts, "expected an http.response.start"
    assert starts[0]["status"] == 200
    headers = dict(starts[0]["headers"])
    assert headers.get(b"content-type", b"").startswith(b"text/event-stream")


@pytest.mark.asyncio
async def test_handle_streamable_http_get_denies_non_owner_session(monkeypatch, caplog):
    """ADR-052 / Codex P1: GET /mcp must enforce session ownership before opening SSE.

    Without this gate, any authenticated caller who knows another user's
    Mcp-Session-Id can subscribe to that session's server-initiated traffic
    and pin the rightful owner out of the single-listener slot.
    """
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    # The validate function returns deny when the session belongs to someone else.
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access",
        AsyncMock(return_value=(False, 403, "Session access denied")),
    )

    counter = tr.transport_get_rejected_counter.labels(outcome="session_denied")
    before = counter._value.get()

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"someone-elses-session"), (b"accept", b"text/event-stream")],
    )

    u_token = user_context_var.set({"email": "intruder@example.com", "is_authenticated": True, "is_admin": False, "teams": ["t1"]})
    try:
        with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
            await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    finally:
        user_context_var.reset(u_token)
    await wrapper.shutdown()
    await reset_server_event_bus()

    assert not sdk.called, "SDK must not be reached on a denied GET"
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 403
    assert counter._value.get() == before + 1
    assert "session ownership check failed" in caplog.text


@pytest.mark.asyncio
async def test_handle_streamable_http_get_denies_unknown_session(monkeypatch):
    """ADR-052 / Codex P1: GET /mcp with a well-formed but nonexistent session id must 404.

    Mirrors the POST behavior — without this, GET returns 200 SSE for any
    session id the caller invents.
    """
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access",
        AsyncMock(return_value=(False, 404, "Session not found")),
    )

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"made-up-session-id"), (b"accept", b"text/event-stream")],
    )

    u_token = user_context_var.set({"email": "user@example.com", "is_authenticated": True, "is_admin": False, "teams": ["t1"]})
    try:
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    finally:
        user_context_var.reset(u_token)
    await wrapper.shutdown()
    await reset_server_event_bus()

    assert not sdk.called
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 404


@pytest.mark.asyncio
async def test_handle_streamable_http_post_response_interception_validates_ownership(monkeypatch, caplog):
    """Codex P1: response-interception path must validate session ownership before complete_request.

    Without this gate, an authenticated caller who knows the victim's
    Mcp-Session-Id plus a pending JSON-RPC ``id`` can POST a forged
    response and complete_request returns 202 — the SDK's normal POST
    auth would never get a chance to reject the cross-session forgery.
    """
    # First-Party
    from mcpgateway.services.notification_service import NotificationService  # pylint: disable=import-outside-toplevel
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    # Force interception path: notification service has a pending request for the victim's session.
    fake_svc = MagicMock(spec=NotificationService)
    fake_svc.has_pending_request = MagicMock(return_value=True)
    fake_svc.complete_request = AsyncMock(side_effect=AssertionError("complete_request must NOT be reached on a denied POST"))
    monkeypatch.setattr(
        "mcpgateway.services.notification_service.get_notification_service",
        lambda: fake_svc,
    )

    # Owner says caller doesn't own the session.
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access",
        AsyncMock(return_value=(False, 403, "Session access denied")),
    )

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","id":"victim-req-7","result":{"content":[]}}'
    scope = _make_scope(
        "/mcp",
        method="POST",
        headers=[(b"mcp-session-id", b"victims-session"), (b"content-type", b"application/json")],
    )
    u_token = user_context_var.set({"email": "intruder@example.com", "is_authenticated": True, "is_admin": False, "teams": ["t1"]})
    try:
        with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
            await wrapper.handle_streamable_http(scope, _make_receive(body), send)
    finally:
        user_context_var.reset(u_token)
    await wrapper.shutdown()
    await reset_server_event_bus()

    assert not sdk.called, "SDK must not be reached on a denied interception POST"
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 403, "interception path must 403 on ownership failure, not 202"
    assert "interception" in caplog.text.lower()


@pytest.mark.asyncio
async def test_handle_streamable_http_get_returns_405_when_feature_disabled(monkeypatch, caplog):
    """ADR-052: ``mcp_get_stream_enabled=False`` keeps the 405 path even with a valid session.

    Operator kill switch must override the spec-conformant SSE handler.
    """
    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    counter = tr.transport_get_rejected_counter.labels(outcome="feature_disabled")
    before = counter._value.get()

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="GET", headers=[(b"mcp-session-id", b"abc-123-valid")])
    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    await wrapper.shutdown()

    assert not sdk.called
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 405
    assert _allow_header(starts[0]) == "POST, DELETE"
    assert counter._value.get() == before + 1
    assert "mcp_get_stream_enabled=False" in caplog.text


@pytest.mark.asyncio
async def test_handle_streamable_http_get_second_listener_returns_409(monkeypatch):
    """ADR-052 single-listener invariant: a second concurrent GET on the same session 409s."""
    # First-Party
    from mcpgateway.services.session_affinity import get_session_affinity, init_session_affinity
    from mcpgateway.transports.server_event_bus import reset_server_event_bus

    await reset_server_event_bus()

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    # Pre-claim the listener slot using the singleton affinity service.
    # First-Party
    from mcpgateway.services.session_affinity import ListenerClaimResult  # pylint: disable=import-outside-toplevel

    init_session_affinity(enable_notifications=False)
    affinity = get_session_affinity()
    sid = "abc-123-listener"
    assert await affinity.claim_listener(sid, "incumbent-conn") is ListenerClaimResult.WON

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", sid.encode()), (b"accept", b"text/event-stream")],
    )
    await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    await wrapper.shutdown()
    await reset_server_event_bus()

    assert not sdk.called
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 409
    headers = dict(starts[0]["headers"])
    assert headers.get(b"retry-after") == b"1"


@pytest.mark.asyncio
async def test_handle_streamable_http_get_wrong_accept_returns_406(monkeypatch):
    """ADR-052: GET /mcp without ``Accept: text/event-stream`` returns 406."""
    # First-Party
    from mcpgateway.transports.server_event_bus import reset_server_event_bus

    await reset_server_event_bus()

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    counter = tr.transport_get_rejected_counter.labels(outcome="not_acceptable")
    before = counter._value.get()

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"abc-123-wrong-accept"), (b"accept", b"application/json")],
    )
    await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    await wrapper.shutdown()
    await reset_server_event_bus()

    assert not sdk.called
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 406
    assert counter._value.get() == before + 1


@pytest.mark.asyncio
async def test_handle_streamable_http_get_bus_unavailable_returns_503(monkeypatch):
    """ADR-052: when the event bus raises after the listener is claimed, return 503 and release the claim."""
    # First-Party
    from mcpgateway.services.session_affinity import (
        get_session_affinity,
        init_session_affinity,
        ListenerClaimResult,
    )
    from mcpgateway.transports.server_event_bus import reset_server_event_bus

    await reset_server_event_bus()

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    init_session_affinity(enable_notifications=False)
    affinity = get_session_affinity()

    sid = "sess-bus-down"

    async def boom():
        raise RuntimeError("simulated bus failure")

    # Lazy-imported inside _handle_get_stream — patch the source module.
    monkeypatch.setattr(
        "mcpgateway.transports.server_event_bus.get_server_event_bus",
        boom,
    )
    counter = tr.transport_get_rejected_counter.labels(outcome="bus_unavailable")
    before = counter._value.get()

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", sid.encode()), (b"accept", b"text/event-stream")],
    )
    await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    await wrapper.shutdown()
    await reset_server_event_bus()

    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 503
    assert counter._value.get() == before + 1
    # Listener claim must have been released so a follow-up GET can succeed.
    assert await affinity.claim_listener(sid, "follow-up") is ListenerClaimResult.WON


@pytest.mark.asyncio
async def test_maybe_intercept_response_post_falls_through_for_request_payloads():
    """Response interceptor must not swallow JSON-RPC request payloads (id present + method present)."""
    # First-Party
    from mcpgateway.services.notification_service import NotificationService
    from mcpgateway.transports.streamablehttp_transport import _maybe_intercept_response_post

    svc = NotificationService()
    body = b'{"jsonrpc":"2.0","method":"tools/call","id":1,"params":{}}'

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    result = await _maybe_intercept_response_post(
        receive=receive,
        mcp_session_id="sess-passthrough",
        notification_service=svc,
    )
    assert result.intercepted is False
    assert result.disconnected is False
    assert result.body == body, "body must be preserved for SDK replay"


@pytest.mark.asyncio
async def test_maybe_intercept_response_post_too_large_returns_prefix_for_replay(monkeypatch):
    """Codex stop-hook regression: over-cap body must fall through to SDK, not 413.

    Large legitimate sampling/createMessage responses can exceed
    ``mcp_body_peek_max_bytes``. The peek path must return the buffered
    prefix with ``too_large=True`` so the dispatch can replay-and-defer
    to the SDK. Hard-rejecting with 413 would strand the upstream
    ``RequestResponder`` AND drop a valid downstream response.
    """
    # First-Party
    from mcpgateway.services.notification_service import NotificationService  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.streamablehttp_transport import _maybe_intercept_response_post  # pylint: disable=import-outside-toplevel

    # Settings are pydantic-validated; patch via the module attribute path.
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_body_peek_max_bytes", 64)

    svc = NotificationService()
    chunks = [
        ({"type": "http.request", "body": b"a" * 50, "more_body": True},),
        ({"type": "http.request", "body": b"b" * 50, "more_body": True},),  # 100 > 64 cap → too_large
        ({"type": "http.request", "body": b"c" * 50, "more_body": False},),
    ]
    idx = [0]

    async def receive():
        msg = chunks[idx[0]][0]
        idx[0] += 1
        return msg

    result = await _maybe_intercept_response_post(
        receive=receive,
        mcp_session_id="sess-large-response",
        notification_service=svc,
    )
    assert result.intercepted is False
    assert result.too_large is True
    assert result.disconnected is False
    assert result.body is not None, "must return prefix for SDK replay-and-defer"
    # The over-cap path passes the cap-busting chunk through to the SDK
    # *verbatim* via ``replay_tail`` instead of slicing it into ``body``.
    # Slicing would copy the chunk into two new bytes objects and double
    # peak memory — defeating the cap as a memory bound. ``body`` only
    # holds the chunks accepted before the cap-busting one arrived.
    assert result.body == b"a" * 50
    # Chunk had more_body=True, so more chunks still need draining
    # from the wire after the replay tail.
    assert result.replay_tail_more_body is True
    assert result.replay_tail == b"b" * 50


@pytest.mark.asyncio
async def test_maybe_intercept_response_post_too_large_on_final_chunk_preserves_tail(monkeypatch):
    """Edge case: the chunk that pushes over the cap is also the last chunk.

    The cap still bounds ``body`` to ``mcp_body_peek_max_bytes`` and the
    over-cap remainder is stashed in ``replay_tail`` with
    ``replay_tail_more_body=False`` (no further chunks pending on the
    original receive).
    """
    # First-Party
    from mcpgateway.services.notification_service import NotificationService  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.streamablehttp_transport import _maybe_intercept_response_post  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_body_peek_max_bytes", 64)

    svc = NotificationService()
    chunks = [
        ({"type": "http.request", "body": b"a" * 50, "more_body": True},),
        ({"type": "http.request", "body": b"b" * 50, "more_body": False},),  # over cap AND final
    ]
    idx = [0]

    async def receive():
        msg = chunks[idx[0]][0]
        idx[0] += 1
        return msg

    result = await _maybe_intercept_response_post(
        receive=receive,
        mcp_session_id="sess-large-final",
        notification_service=svc,
    )
    assert result.intercepted is False
    assert result.too_large is True
    assert result.body == b"a" * 50
    assert result.replay_tail_more_body is False
    assert result.replay_tail == b"b" * 50


@pytest.mark.asyncio
async def test_drain_request_body_does_not_double_buffer_oversize_chunk(monkeypatch):
    """Codex P2 regression: a single multi-MB ASGI chunk must not be double-buffered.

    uvicorn/h11 commonly hands the entire request body over in one
    ``http.request`` event. The peek path must not slice that chunk
    into ``body`` plus a remainder — slicing copies the chunk into two
    new bytes objects and doubles peak memory, defeating the cap as a
    memory bound. Instead, ``body`` stays at whatever was buffered
    *before* the cap-busting chunk arrived (``b""`` here, since the
    huge chunk is the first one), and the chunk is passed through
    verbatim via ``replay_tail`` so the SDK still sees the full body.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _drain_request_body  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_body_peek_max_bytes", 1024)

    huge = b"x" * (4 * 1024 * 1024)  # 4 MB single chunk
    delivered = [{"type": "http.request", "body": huge, "more_body": False}]
    idx = [0]

    async def receive():
        msg = delivered[idx[0]]
        idx[0] += 1
        return msg

    result = await _drain_request_body(receive)
    assert result.too_large is True
    assert result.body == b"", "body must not absorb any bytes from the cap-busting chunk"
    assert result.replay_tail is huge, "the original chunk must pass through verbatim, not via a slice copy"
    assert result.replay_tail_more_body is False


@pytest.mark.asyncio
async def test_make_replay_receive_replays_prefix_tail_then_defers():
    """Replay receive yields prefix, then truncated tail, then defers to downstream."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _make_replay_receive  # pylint: disable=import-outside-toplevel

    downstream_chunks = [
        {"type": "http.request", "body": b"WIRE", "more_body": False},
    ]
    idx = [0]

    async def downstream_receive():
        msg = downstream_chunks[idx[0]]
        idx[0] += 1
        return msg

    replay = _make_replay_receive(
        b"PREFIX",
        downstream_receive,
        replay_tail=b"TAIL",
        replay_tail_more_body=True,
    )

    first = await replay()
    assert first == {"type": "http.request", "body": b"PREFIX", "more_body": True}

    second = await replay()
    assert second == {"type": "http.request", "body": b"TAIL", "more_body": True}

    third = await replay()
    assert third == {"type": "http.request", "body": b"WIRE", "more_body": False}


@pytest.mark.asyncio
async def test_make_replay_receive_signals_complete_when_prefix_is_whole_body():
    """No-truncation path keeps the existing fast-path semantics.

    When the peek captured the full body, the replay yields a single
    complete chunk and downstream receive only fires for later
    disconnect signals.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _make_replay_receive  # pylint: disable=import-outside-toplevel

    async def downstream_receive():
        return {"type": "http.disconnect"}

    replay = _make_replay_receive(b"WHOLE", downstream_receive)

    first = await replay()
    assert first == {"type": "http.request", "body": b"WHOLE", "more_body": False}

    second = await replay()
    assert second == {"type": "http.disconnect"}


def test_accepts_event_stream_handles_q_values_and_case():
    """Codex P3 regression: Accept parser must honour ``q=0`` and case-insensitive media types.

    Substring matching gets both edges wrong: ``Text/Event-Stream`` is
    rejected and ``text/event-stream;q=0`` is accepted.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _accepts_event_stream  # pylint: disable=import-outside-toplevel

    # Permissive cases.
    assert _accepts_event_stream("text/event-stream") is True
    assert _accepts_event_stream("text/event-stream;charset=utf-8") is True
    assert _accepts_event_stream("Text/Event-Stream") is True, "case-insensitive per RFC 7231"
    assert _accepts_event_stream("text/event-stream;q=0.9") is True
    assert _accepts_event_stream("application/json, text/event-stream") is True
    assert _accepts_event_stream("*/*") is True
    assert _accepts_event_stream("text/*") is True
    assert _accepts_event_stream("") is True, "empty header → no preference"

    # Rejection cases.
    assert _accepts_event_stream("text/event-stream;q=0") is False, "q=0 means explicit refusal"
    assert _accepts_event_stream("application/json") is False
    assert _accepts_event_stream("text/html, application/xml") is False
    assert _accepts_event_stream("*/*;q=0") is False, "wildcard with q=0 is still refusal"


def test_bucket_method_label_caps_cardinality():
    """Codex P2 regression: events-delivered metric label must come from a finite allowlist.

    Without bucketing, ``method`` flows straight from upstream JSON-RPC
    traffic and a buggy/malicious MCP server can explode Prometheus
    cardinality. The allowlist bucket guarantees a bounded label set.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _bucket_method_label  # pylint: disable=import-outside-toplevel

    # Known MCP methods round-trip verbatim.
    assert _bucket_method_label("notifications/initialized") == "notifications/initialized"
    assert _bucket_method_label("sampling/createMessage") == "sampling/createMessage"
    assert _bucket_method_label("ping") == "ping"

    # Unknown / arbitrary upstream methods fall into a single bucket.
    assert _bucket_method_label("custom.attacker.method") == "other"
    assert _bucket_method_label("notifications/custom_namespace") == "other"
    assert _bucket_method_label("a" * 4096) == "other", "unbounded-length input must NOT pass through"

    # Missing / non-string input falls into the explicit unknown bucket.
    assert _bucket_method_label(None) == "unknown"
    assert _bucket_method_label("") == "unknown"
    assert _bucket_method_label(123) == "unknown"  # type: ignore[arg-type]


def test_resolve_intercept_target_swallows_service_not_initialized():
    """Early-boot path: NotificationService not initialized → return None, never raise.

    Locks in the narrow ``except RuntimeError``: if a future change
    started swallowing arbitrary exceptions here, it would silently
    disable interception for every in-flight server-initiated
    request response. The narrow catch is a deliberate guard.
    """
    # First-Party
    import mcpgateway.transports.streamablehttp_transport as transport_mod  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.streamablehttp_transport import _resolve_intercept_target  # pylint: disable=import-outside-toplevel

    # Bypass the cached module ref so the test patches the live import.
    transport_mod._notification_service_module = None

    def _raise_not_init():
        raise RuntimeError("NotificationService not initialized")

    with patch("mcpgateway.services.notification_service.get_notification_service", side_effect=_raise_not_init):
        assert _resolve_intercept_target("POST", "sess-x") is None

    # Non-RuntimeError exceptions must propagate (locking in the narrow catch).
    def _raise_value():
        raise ValueError("bug in has_pending_request")

    with patch("mcpgateway.services.notification_service.get_notification_service", side_effect=_raise_value):
        with pytest.raises(ValueError, match="bug in has_pending_request"):
            _resolve_intercept_target("POST", "sess-x")


def test_body_peek_result_invariant_validator_rejects_invalid_combinations():
    """The __post_init__ validator must catch every combination its docstring promises.

    The dataclass is the load-bearing safety net for the dispatch
    helper's "body is None on fall-through is impossible" assumption.
    A regression that quietly weakens any of these checks would let an
    invalid result reach _dispatch_peek_outcome and cascade.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _BodyPeekResult  # pylint: disable=import-outside-toplevel

    # body=None ⇒ disconnected=True
    with pytest.raises(ValueError, match="body=None"):
        _BodyPeekResult(body=None, intercepted=False, disconnected=False)

    # body=None must not carry intercepted/too_large/replay_tail
    with pytest.raises(ValueError, match="disconnected result"):
        _BodyPeekResult(body=None, intercepted=False, disconnected=True, too_large=True)
    with pytest.raises(ValueError, match="disconnected result"):
        _BodyPeekResult(body=None, intercepted=True, disconnected=True)

    # intercepted ⇒ NOT too_large
    with pytest.raises(ValueError, match="mutually exclusive"):
        _BodyPeekResult(body=b"x", intercepted=True, too_large=True, replay_tail=b"y")

    # intercepted ⇒ no replay_tail (would be silently swallowed by 202 path)
    with pytest.raises(ValueError, match="intercepted result must not carry replay_tail"):
        _BodyPeekResult(body=b"x", intercepted=True, replay_tail=b"y")

    # too_large ⇒ replay_tail non-empty
    with pytest.raises(ValueError, match="too_large result must carry the replay_tail"):
        _BodyPeekResult(body=b"x", intercepted=False, too_large=True, replay_tail=b"")

    # replay_tail_more_body ⇒ replay_tail non-empty
    with pytest.raises(ValueError, match="replay_tail_more_body=True requires"):
        _BodyPeekResult(body=b"x", intercepted=False, replay_tail=b"", replay_tail_more_body=True)

    # Valid shapes round-trip without raising
    _BodyPeekResult(body=None, intercepted=False, disconnected=True)
    _BodyPeekResult(body=b"hello", intercepted=False)
    _BodyPeekResult(body=b"hello", intercepted=True)
    _BodyPeekResult(body=b"prefix", intercepted=False, too_large=True, replay_tail=b"tail", replay_tail_more_body=True)


def _make_chunked_receive(*chunks):
    """Build an ASGI receive() that yields each chunk in turn."""
    state = {"i": 0}

    async def receive():
        msg = chunks[state["i"]]
        state["i"] += 1
        return msg

    return receive


@pytest.mark.asyncio
async def test_maybe_short_circuit_notification_intercepts_real_notification():
    """A single-message JSON-RPC notification (no ``id``) → 202 short-circuit."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _maybe_short_circuit_notification  # pylint: disable=import-outside-toplevel

    receive = _make_chunked_receive(
        {"type": "http.request", "body": b'{"jsonrpc":"2.0","method":"notifications/initialized"}', "more_body": False},
    )
    result = await _maybe_short_circuit_notification(receive)
    assert result.intercepted is True
    assert result.disconnected is False
    assert result.too_large is False


@pytest.mark.asyncio
async def test_maybe_short_circuit_notification_falls_through_for_request_with_id():
    """A request (has ``id``) must NOT be intercepted — silently 202'ing it would strand the caller forever."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _maybe_short_circuit_notification  # pylint: disable=import-outside-toplevel

    receive = _make_chunked_receive(
        {"type": "http.request", "body": b'{"jsonrpc":"2.0","id":"1","method":"tools/list"}', "more_body": False},
    )
    result = await _maybe_short_circuit_notification(receive)
    assert result.intercepted is False
    assert result.body is not None, "body must be returned for SDK replay"


@pytest.mark.asyncio
async def test_maybe_short_circuit_notification_falls_through_for_batch():
    """A JSON-RPC batch array must NOT be short-circuited; the SDK handles batches."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _maybe_short_circuit_notification  # pylint: disable=import-outside-toplevel

    receive = _make_chunked_receive(
        {"type": "http.request", "body": b'[{"jsonrpc":"2.0","method":"a"},{"jsonrpc":"2.0","method":"b"}]', "more_body": False},
    )
    result = await _maybe_short_circuit_notification(receive)
    assert result.intercepted is False
    assert result.body is not None


@pytest.mark.asyncio
async def test_maybe_short_circuit_notification_falls_through_for_malformed_json():
    """A body that doesn't parse as JSON must NOT be intercepted."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _maybe_short_circuit_notification  # pylint: disable=import-outside-toplevel

    receive = _make_chunked_receive(
        {"type": "http.request", "body": b"not json at all }{[", "more_body": False},
    )
    result = await _maybe_short_circuit_notification(receive)
    assert result.intercepted is False
    assert result.body is not None


@pytest.mark.asyncio
async def test_maybe_short_circuit_notification_falls_through_when_too_large():
    """Over-cap bodies must NOT be intercepted — fall through to SDK with the cap-busting chunk preserved."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _maybe_short_circuit_notification  # pylint: disable=import-outside-toplevel

    monkey_settings = tr.settings  # capture so we can restore
    original_cap = monkey_settings.mcp_body_peek_max_bytes
    monkey_settings.mcp_body_peek_max_bytes = 32
    try:
        receive = _make_chunked_receive(
            {"type": "http.request", "body": b'{"jsonrpc":"2.0","method":"a"}' * 5, "more_body": False},
        )
        result = await _maybe_short_circuit_notification(receive)
        assert result.intercepted is False
        assert result.too_large is True
        assert result.replay_tail, "cap-busting chunk preserved for SDK replay"
    finally:
        monkey_settings.mcp_body_peek_max_bytes = original_cap


@pytest.mark.asyncio
async def test_maybe_short_circuit_notification_returns_disconnected_on_client_drop():
    """Client disconnect mid-body must NOT replay a truncated body to the SDK."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _maybe_short_circuit_notification  # pylint: disable=import-outside-toplevel

    receive = _make_chunked_receive(
        {"type": "http.request", "body": b'{"jsonrpc":"2.0","method":"par', "more_body": True},
        {"type": "http.disconnect"},
    )
    result = await _maybe_short_circuit_notification(receive)
    assert result.disconnected is True
    assert result.body is None


@pytest.mark.asyncio
async def test_maybe_intercept_response_post_intercepts_held_responder(monkeypatch):
    """Held server-initiated request → matched response → ``intercepted=True``.

    Covers the transport-side dispatch path where the body-peek matches a
    held responder via NotificationService.complete_request — no transport
    test previously exercised the ``intercepted=True`` path (only the
    fall-through and disconnect branches were covered).
    """
    # First-Party
    from mcpgateway.services.notification_service import NotificationService  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.streamablehttp_transport import _maybe_intercept_response_post  # pylint: disable=import-outside-toplevel

    svc = NotificationService()
    monkeypatch.setattr(svc, "complete_request", AsyncMock(return_value=True))

    receive = _make_chunked_receive(
        {"type": "http.request", "body": b'{"jsonrpc":"2.0","id":"req-7","result":{"content":[]}}', "more_body": False},
    )
    result = await _maybe_intercept_response_post(
        receive=receive,
        mcp_session_id="sess-intercept",
        notification_service=svc,
    )
    assert result.intercepted is True
    assert result.disconnected is False
    assert result.too_large is False
    svc.complete_request.assert_awaited_once()
    args, _kwargs = svc.complete_request.await_args
    assert args[0] == "sess-intercept"
    assert args[1] == "req-7"


@pytest.mark.asyncio
async def test_maybe_intercept_response_post_signals_disconnect_without_replay():
    """ADR-052 (silent-failure fix): ``http.disconnect`` mid-body must NOT replay a truncated body."""
    # First-Party
    from mcpgateway.services.notification_service import NotificationService
    from mcpgateway.transports.streamablehttp_transport import _maybe_intercept_response_post

    svc = NotificationService()
    chunks = [
        ({"type": "http.request", "body": b'{"jsonrpc":"2.0","id":"1","resu', "more_body": True},),
        ({"type": "http.disconnect"},),
    ]
    idx = [0]

    async def receive():
        msg = chunks[idx[0]][0]
        idx[0] += 1
        return msg

    result = await _maybe_intercept_response_post(
        receive=receive,
        mcp_session_id="sess-disconnect",
        notification_service=svc,
    )
    assert result.intercepted is False
    assert result.disconnected is True
    assert result.body is None, "must NOT return truncated body for replay"


@pytest.mark.asyncio
async def test_handle_streamable_http_get_heartbeat_loss_closes_stream_then_reclaim_succeeds(monkeypatch):
    """ADR-052: heartbeat-induced claim loss must close the SSE response so a second listener can re-claim.

    Regression test for the single-listener invariant: if the heartbeat
    loop reports the claim is no longer ours (Redis preemption, TTL
    expiry, or sustained heartbeat failure), the active SSE stream
    must close before another GET can take the slot. Otherwise the
    original stream and a new claimant would coexist and both would
    receive every server-initiated message.
    """
    # First-Party
    from mcpgateway.services.session_affinity import (  # pylint: disable=import-outside-toplevel
        get_session_affinity,
        init_session_affinity,
        ListenerClaimResult,
    )
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)
    affinity = get_session_affinity()

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")
    # Tight TTL so the heartbeat fires inside the test window.
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_listener_ttl_seconds", 1)

    sid = "sess-heartbeat-loss"

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, _messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", sid.encode()), (b"accept", b"text/event-stream")],
    )

    # Forcibly drop the listener claim from under the active GET.
    # The heartbeat loop's next refresh attempt will see it's gone,
    # tolerate the configured number of misses, then signal close.
    async def kick_claim_out():
        await asyncio.sleep(0.4)
        # Simulate a Redis-side preemption: clear the in-memory dict
        # outright. The original GET's connection_id is now orphaned.
        affinity._listener_claims.clear()  # noqa: SLF001 — test preemption simulation

    kicker = asyncio.create_task(kick_claim_out())

    async def receive_keepalive():
        # Hold the connection open longer than the heartbeat window so
        # the heartbeat actually runs and detects the loss.
        await asyncio.sleep(3.0)
        return {"type": "http.disconnect"}

    try:
        await asyncio.wait_for(
            wrapper.handle_streamable_http(scope, receive_keepalive, send),
            timeout=5.0,
        )
    except asyncio.TimeoutError:
        pass
    await kicker
    await wrapper.shutdown()
    await reset_server_event_bus()

    # After the original stream closed, a second client must be able to
    # claim the now-vacated slot.
    assert await affinity.claim_listener(sid, "second-client") is ListenerClaimResult.WON


@pytest.mark.asyncio
async def test_handle_streamable_http_get_replays_from_last_event_id(monkeypatch):
    """ADR-052 resume: ``Last-Event-Id`` causes replay of buffered events on connect."""
    # Third-Party
    from mcp_types import JSONRPCMessage, JSONRPCNotification

    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import (
        get_server_event_bus,
        reset_server_event_bus,
    )

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    sid = "abc-123-resume"
    bus = await get_server_event_bus()
    eid_a = await bus.publish(sid, JSONRPCNotification(jsonrpc="2.0", method="notifications/a"))
    eid_b = await bus.publish(sid, JSONRPCNotification(jsonrpc="2.0", method="notifications/b"))

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[
            (b"mcp-session-id", sid.encode()),
            (b"accept", b"text/event-stream"),
            (b"last-event-id", eid_a.encode()),
        ],
    )

    async def disconnect_after_replay():
        # Hold the stream open just long enough for the replay events to flush
        # through SSE serialization, then signal client disconnect.
        await asyncio.sleep(0.2)
        return {"type": "http.disconnect"}

    try:
        await asyncio.wait_for(
            wrapper.handle_streamable_http(scope, disconnect_after_replay, send),
            timeout=2.0,
        )
    except asyncio.TimeoutError:
        pass
    await wrapper.shutdown()
    await reset_server_event_bus()

    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 200
    body_chunks = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    # Replay must include eid_b but NOT eid_a (Last-Event-Id is exclusive).
    assert eid_b.encode() in body_chunks
    assert b"notifications/b" in body_chunks
    assert eid_a.encode() not in body_chunks


@pytest.mark.asyncio
async def test_handle_streamable_http_get_closes_bus_subscription_on_disconnect(monkeypatch):
    """ADR-052 cleanup: client disconnect must aclose() the bus subscription.

    Without this, every cancelled GET stream leaks the per-listener
    queue (in-memory) or the pubsub connection (Redis). The cleanup is
    silenced behind try/except so a regression that drops the
    aclose() call would be invisible — this test wraps the bus to
    assert the call actually fires.
    """
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import (  # pylint: disable=import-outside-toplevel
        get_server_event_bus,
        reset_server_event_bus,
    )

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    bus = await get_server_event_bus()
    aclose_calls: list[str] = []

    # Wrap the bus's subscribe() so we can intercept the async iterator's aclose.
    original_subscribe = bus.subscribe

    def wrapped_subscribe(session_id, *, last_event_id=None):
        underlying = original_subscribe(session_id, last_event_id=last_event_id)

        class _TrackingIter:
            """Forwards iteration to the real bus iterator, records aclose."""

            def __aiter__(self):
                return self

            async def __anext__(self):
                return await underlying.__anext__()

            async def aclose(self):
                aclose_calls.append(session_id)
                await underlying.aclose()

        return _TrackingIter()

    monkeypatch.setattr(bus, "subscribe", wrapped_subscribe)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, _messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sid-aclose-check"), (b"accept", b"text/event-stream")],
    )

    async def disconnect_after_start():
        await asyncio.sleep(0.1)
        return {"type": "http.disconnect"}

    try:
        await asyncio.wait_for(
            wrapper.handle_streamable_http(scope, disconnect_after_start, send),
            timeout=2.0,
        )
    except asyncio.TimeoutError:
        pass
    await wrapper.shutdown()
    await reset_server_event_bus()

    assert aclose_calls == ["sid-aclose-check"], "bus_iter.aclose must fire exactly once on client disconnect"


@pytest.mark.asyncio
async def test_handle_streamable_http_get_preempt_then_reclaim_replays_gap_event(monkeypatch):
    """ADR-052 fanout: an event published between preemption and reclaim must reach the next listener.

    The single-listener invariant means at most one stream is live at a
    time, but published events buffer in the bus's event store. A
    second listener that resumes with ``Last-Event-Id`` must see events
    that landed during the gap — otherwise multi-node fanout silently
    loses messages whenever a heartbeat-loss preemption races with a
    publish.
    """
    # Third-Party
    from mcp_types import JSONRPCMessage, JSONRPCNotification  # pylint: disable=import-outside-toplevel

    # First-Party
    from mcpgateway.services.session_affinity import (  # pylint: disable=import-outside-toplevel
        get_session_affinity,
        init_session_affinity,
    )
    from mcpgateway.transports.server_event_bus import (  # pylint: disable=import-outside-toplevel
        get_server_event_bus,
        reset_server_event_bus,
    )

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)
    affinity = get_session_affinity()

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    sid = "sid-preempt-gap"
    bus = await get_server_event_bus()
    # Pre-existing event the first listener saw (we'll resume after this id).
    eid_before = await bus.publish(sid, JSONRPCNotification(jsonrpc="2.0", method="notifications/before"))

    # Simulate a previous listener having held the slot, then losing it
    # via heartbeat preemption. The transport's heartbeat-loss test
    # already exercises that preemption path; here we just leave the
    # claim slot vacant and publish a "gap" event before the second
    # listener resumes.
    eid_gap = await bus.publish(sid, JSONRPCNotification(jsonrpc="2.0", method="notifications/gap"))

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[
            (b"mcp-session-id", sid.encode()),
            (b"accept", b"text/event-stream"),
            (b"last-event-id", eid_before.encode()),
        ],
    )

    async def disconnect_after_replay():
        await asyncio.sleep(0.2)
        return {"type": "http.disconnect"}

    try:
        await asyncio.wait_for(
            wrapper.handle_streamable_http(scope, disconnect_after_replay, send),
            timeout=2.0,
        )
    except asyncio.TimeoutError:
        pass
    await wrapper.shutdown()
    await reset_server_event_bus()

    # Sanity: the in-memory backend assigned distinct event ids and the
    # affinity slot is reusable for the next listener.
    assert eid_before != eid_gap
    assert affinity is not None  # singleton resolved cleanly
    body_chunks = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    # The gap event published *between* the previous listener's last
    # seen event and this listener's claim must replay through.
    assert eid_gap.encode() in body_chunks, "gap event must reach the second listener via Last-Event-Id replay"
    assert b"notifications/gap" in body_chunks
    # The pre-resume event must NOT replay (Last-Event-Id is exclusive).
    assert eid_before.encode() not in body_chunks


@pytest.mark.asyncio
async def test_streamable_http_auth_allows_authenticated_oauth_server_on_get(monkeypatch):
    """Symmetric to the unauthenticated 401 case: a valid token on GET /mcp must reach the handler.

    The unauthenticated 401 case is covered by
    ``test_streamable_http_auth_rejects_unauthenticated_oauth_server_on_get``.
    Without this symmetric check, a future change that gated GET on
    OAuth incorrectly (e.g. checking method != "GET") would silently
    block legitimate authenticated streams.
    """

    async def fake_verify(token):
        return {
            "sub": "user@example.com",
            "teams": ["team1"],
            "user": {"is_admin": False},
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_auth_cache = MagicMock()
    mock_auth_cache.get_team_membership_valid_sync.return_value = True

    scope = _make_scope("/servers/abc123def/mcp", method="GET", headers=[(b"authorization", b"Bearer valid-token")])
    called = []

    async def send(msg):
        called.append(msg)

    with patch("mcpgateway.cache.auth_cache.get_auth_cache", return_value=mock_auth_cache):
        result = await streamable_http_auth(scope, None, send)
    assert result is True, "auth middleware must allow authenticated GET to oauth_enabled server"
    assert called == [], "no error response should be sent"

    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("is_authenticated") is True


@pytest.mark.asyncio
async def test_handle_streamable_http_get_server_scoped_405_after_validation(monkeypatch):
    """Server-scoped GET /servers/{id}/mcp 405s only after server-id validates successfully (#4205)."""
    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", False)
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    await wrapper.handle_streamable_http(_make_scope("/servers/abc/mcp", method="GET"), _make_receive(b""), send)
    await wrapper.shutdown()

    assert not sdk.called
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 405


@pytest.mark.asyncio
async def test_handle_streamable_http_get_nonexistent_server_returns_404_not_405(monkeypatch):
    """GET /servers/{bogus}/mcp still 404s — 405 must not mask server-id validation (#4205)."""
    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", False)
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=False))

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    await wrapper.handle_streamable_http(_make_scope("/servers/bogus/mcp", method="GET"), _make_receive(b""), send)
    await wrapper.shutdown()

    assert not sdk.called
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 404
    # A 404 must not leak an `Allow` header — that header is exclusive to the
    # 405 branch and advertises endpoint existence. If it appeared here, a
    # client probing for valid server IDs would learn "the server doesn't
    # exist, but POST/DELETE are allowed," which is a small enumeration leak.
    assert _allow_header(starts[0]) is None


# ---------------------------------------------------------------------------
# Group 5: Internally forwarded paths (lines 1380-1464)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_forwarded_non_post_returns_200(monkeypatch):
    """Test forwarded non-POST request returns 200 OK (line 1385-1389)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="DELETE", headers=[(b"x-forwarded-internally", b"true")])

    await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    await wrapper.shutdown()
    assert messages[0]["status"] == 200
    assert messages[1]["body"] == b'{"jsonrpc":"2.0","result":{}}'


@pytest.mark.asyncio
async def test_forwarded_post_routes_to_rpc(monkeypatch):
    """Test forwarded POST routes to /rpc via httpx (lines 1393-1461)."""
    # Third-Party

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","method":"tools/list","id":1}'
    scope = _make_scope(
        "/mcp",
        method="POST",
        headers=[
            (b"x-forwarded-internally", b"true"),
            (b"mcp-session-id", b"sess-123"),
        ],
    )

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{"tools":[]},"id":1}'

    with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc:
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, _make_receive(body), send)

    await wrapper.shutdown()
    assert messages[0]["status"] == 200


@pytest.mark.asyncio
async def test_forwarded_post_routes_to_rpc_multipart_body_and_auth_header(monkeypatch):
    """Cover multipart request body handling and auth header copy for forwarded internal requests (lines 1396-1460)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    part1 = b'{"jsonrpc":"2.0","method":"tools/l'
    part2 = b'ist","id":1}'
    scope = _make_scope(
        "/mcp",
        method="POST",
        headers=[
            (b"x-forwarded-internally", b"true"),
            (b"authorization", b"Bearer abc"),
        ],
    )

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{},"id":1}'

    receive = _make_receive_sequence(
        [
            {"type": "http.unknown"},
            {"type": "http.request", "body": part1, "more_body": True},
            {"type": "http.request", "body": part2, "more_body": False},
        ]
    )

    with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc:
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, receive, send)

    await wrapper.shutdown()
    assert messages[0]["status"] == 200
    assert mock_post_rpc.call_args.kwargs["headers"]["authorization"] == "Bearer abc"
    # No client mcp-session-id was provided -> should not be echoed back
    assert b"mcp-session-id" not in [h[0] for h in messages[0]["headers"]]


@pytest.mark.asyncio
async def test_forwarded_post_empty_body_returns_202(monkeypatch):
    """Test forwarded POST with empty body returns 202 (line 1406-1410)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"x-forwarded-internally", b"true")])

    await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    await wrapper.shutdown()
    assert messages[0]["status"] == 202


@pytest.mark.asyncio
async def test_forwarded_post_notification_returns_202(monkeypatch):
    """Test forwarded POST with notification method returns 202 (line 1417-1421)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
    scope = _make_scope("/mcp", method="POST", headers=[(b"x-forwarded-internally", b"true")])

    await wrapper.handle_streamable_http(scope, _make_receive(body), send)
    await wrapper.shutdown()
    assert messages[0]["status"] == 202


@pytest.mark.asyncio
async def test_forwarded_post_disconnect_returns_early(monkeypatch):
    """Test forwarded POST with disconnect during body read returns early (line 1402-1403)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"x-forwarded-internally", b"true")])

    await wrapper.handle_streamable_http(scope, _make_receive_disconnect(), send)
    await wrapper.shutdown()
    assert messages == []  # No response sent


@pytest.mark.asyncio
async def test_forwarded_post_exception_falls_through(monkeypatch):
    """Test forwarded POST exception falls through to SDK handling (line 1463-1465)."""

    sdk_called = False

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            nonlocal sdk_called
            sdk_called = True
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"sdk"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","method":"tools/list","id":1}'
    scope = _make_scope("/mcp", method="POST", headers=[(b"x-forwarded-internally", b"true")])

    with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc:
        mock_post_rpc.side_effect = Exception("httpx fail")

        await wrapper.handle_streamable_http(scope, _make_receive(body), send)

    await wrapper.shutdown()
    assert sdk_called


@pytest.mark.asyncio
async def test_forwarded_post_injects_server_id_from_url(monkeypatch):
    """Test internally-forwarded POST injects server_id when params dict is missing.

    Verifies server_id extraction from /servers/{server_id}/mcp URL pattern is
    injected into newly-created params dict before forwarding to /rpc.
    """
    # Third-Party
    import meteorjson as orjson

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    server_id = "abc-123-def-456"  # Valid hex format matching regex pattern
    send, messages = _make_send_collector()
    # Body WITHOUT params field - this triggers line 1865 (params dict creation)
    body = b'{"jsonrpc":"2.0","method":"tools/list","id":1}'
    scope = _make_scope(
        f"/servers/{server_id}/mcp",
        method="POST",
        headers=[(b"x-forwarded-internally", b"true")],
    )

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{"tools":[]},"id":1}'

    with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc:
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, _make_receive(body), send)

        # Verify the POST to /rpc includes server_id in params (created if missing)
        mock_post_rpc.assert_called_once()
        posted_content = mock_post_rpc.call_args.kwargs["content"]
        posted_json = orjson.loads(posted_content)

        assert "params" in posted_json, "params dict should be created when missing"
        assert posted_json["params"]["server_id"] == server_id

    await wrapper.shutdown()
    assert messages[0]["status"] == 200


@pytest.mark.asyncio
async def test_forwarded_post_injects_server_id_with_existing_params(monkeypatch):
    """Test internally-forwarded POST injects server_id into existing params dict.

    Verifies that when params already contains other keys, server_id is merged
    in without overwriting existing values.
    """
    # Third-Party
    import meteorjson as orjson

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    server_id = "abc-123-def-456"
    send, messages = _make_send_collector()
    # Body WITH existing params containing other keys
    body = b'{"jsonrpc":"2.0","method":"tools/list","params":{"cursor":"page2","extra":"value"},"id":1}'
    scope = _make_scope(
        f"/servers/{server_id}/mcp",
        method="POST",
        headers=[(b"x-forwarded-internally", b"true")],
    )

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{"tools":[]},"id":1}'

    with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc:
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, _make_receive(body), send)

        mock_post_rpc.assert_called_once()
        posted_content = mock_post_rpc.call_args.kwargs["content"]
        posted_json = orjson.loads(posted_content)

        assert posted_json["params"]["server_id"] == server_id
        assert posted_json["params"]["cursor"] == "page2", "Existing params should be preserved"
        assert posted_json["params"]["extra"] == "value", "Existing params should be preserved"

    await wrapper.shutdown()
    assert messages[0]["status"] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params_value,params_json",
    [
        ("null", b'{"jsonrpc":"2.0","method":"tools/list","params":null,"id":1}'),
        ("empty list", b'{"jsonrpc":"2.0","method":"tools/list","params":[],"id":1}'),
    ],
)
async def test_forwarded_post_injects_server_id_with_non_dict_params(monkeypatch, params_value, params_json):
    """Test internally-forwarded POST handles non-dict params (null, list) gracefully.

    Verifies that params is coerced to a dict and server_id is injected
    instead of crashing with TypeError and falling through to the SDK path.
    """
    # Third-Party
    import meteorjson as orjson

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not fall through to SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    server_id = "abc-123-def-456"
    send, messages = _make_send_collector()
    scope = _make_scope(
        f"/servers/{server_id}/mcp",
        method="POST",
        headers=[(b"x-forwarded-internally", b"true")],
    )

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{"tools":[]},"id":1}'

    with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc:
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, _make_receive(params_json), send)

        # Must reach /rpc (not fall through to SDK)
        mock_post_rpc.assert_called_once()
        posted_content = mock_post_rpc.call_args.kwargs["content"]
        posted_json = orjson.loads(posted_content)

        assert isinstance(posted_json["params"], dict), f"params should be dict, was {type(posted_json['params'])}"
        assert posted_json["params"]["server_id"] == server_id

    await wrapper.shutdown()
    assert messages[0]["status"] == 200


@pytest.mark.asyncio
async def test_forwarded_post_no_server_id_in_url_no_injection(monkeypatch):
    """Test internally-forwarded POST without server_id pattern in URL does not inject server_id.

    Verifies that requests to paths like /mcp (without /servers/{id}/) don't get
    server_id injection, ensuring the fix only applies to the correct URL pattern.
    """
    # Third-Party
    import meteorjson as orjson

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    original_body = b'{"jsonrpc":"2.0","method":"tools/list","params":{"other":"value"},"id":1}'
    scope = _make_scope(
        "/mcp",  # No /servers/{id}/ pattern
        method="POST",
        headers=[(b"x-forwarded-internally", b"true")],
    )

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{"tools":[]},"id":1}'

    with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc:
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, _make_receive(original_body), send)

        # Verify the POST to /rpc does NOT include server_id
        mock_post_rpc.assert_called_once()
        posted_content = mock_post_rpc.call_args.kwargs["content"]
        posted_json = orjson.loads(posted_content)

        # Body should be unchanged - no server_id injection
        assert posted_json["params"] == {"other": "value"}
        assert "server_id" not in posted_json["params"]

    await wrapper.shutdown()
    assert messages[0]["status"] == 200


@pytest.mark.asyncio
async def test_forwarded_post_denies_non_owner_session_access(monkeypatch):
    """Internally forwarded requests must deny when session owner does not match requester."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access", AsyncMock(return_value=(False, 403, "Session access denied")))
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","method":"ping","id":"x1"}'
    scope = _make_scope("/mcp", method="POST", headers=[(b"x-forwarded-internally", b"true"), (b"mcp-session-id", b"sess-abc")])

    with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc:
        await wrapper.handle_streamable_http(scope, _make_receive(body), send)

        mock_post_rpc.assert_not_awaited()

    await wrapper.shutdown()
    assert messages[0]["status"] == 403


@pytest.mark.asyncio
async def test_forwarded_post_notification_no_server_id_injection(monkeypatch):
    """Test internally-forwarded notification does not inject server_id.

    Notifications return 202 early and should not go through server_id injection
    or routing to /rpc, even if the URL contains /servers/{id}/.
    """

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    server_id = "test-server-456"
    send, messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
    scope = _make_scope(
        f"/servers/{server_id}/mcp",
        method="POST",
        headers=[(b"x-forwarded-internally", b"true")],
    )

    # No httpx mock needed - should return 202 before any HTTP call
    await wrapper.handle_streamable_http(scope, _make_receive(body), send)

    await wrapper.shutdown()
    # Should return 202 Accepted for notification, not route to /rpc
    assert messages[0]["status"] == 202


@pytest.mark.asyncio
async def test_local_affinity_post_injects_server_id_regression(monkeypatch):
    """Test local-owner affinity POST still injects server_id (regression test).

    Verifies that the existing server_id injection for local-owner requests
    (lines 1565-1572) continues to work after the internally-forwarded fix.
    """
    # Third-Party
    import meteorjson as orjson

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            pass

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))
    monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", True)
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    server_id = "abc-def-123-456"  # Valid hex format
    original_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    scope = _make_scope(f"/servers/{server_id}/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1")])
    receive = _make_receive(original_body)
    send, messages = _make_send_collector()

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{},"id":1}'

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
        patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc,
    ):
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, receive, send)

        # Verify server_id was injected in local-owner branch
        mock_post_rpc.assert_called_once()
        posted_content = mock_post_rpc.call_args.kwargs["content"]
        posted_json = orjson.loads(posted_content)

        assert "params" in posted_json
        assert posted_json["params"]["server_id"] == server_id

    await wrapper.shutdown()


@pytest.mark.asyncio
async def test_local_affinity_post_dispatches_to_internal_endpoint_with_auth_context(monkeypatch):
    """Owner-direct affinity POST dispatches to the trusted-internal /_internal/mcp/rpc.

    Closes the coverage gap for the local-owner path: instead of re-authenticating
    against public /rpc (which only understands ContextForge JWTs/cookies and would
    401 virtual-server OAuth or MCP_REQUIRE_AUTH=false public-only sessions), the
    owner dispatches through the trusted in-process helper with the edge-validated
    auth context. The helper adds the affinity marker and HMAC. The originating
    Authorization header is preserved for the CSRF bearer short-circuit.
    """
    # Third-Party
    import meteorjson as orjson

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            pass

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))
    # Deterministic auth context regardless of request-scoped state.
    monkeypatch.setattr(tr, "get_streamable_http_auth_context", lambda: {"email": "u@example.com"})

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    server_id = "abc-def-123-456"
    body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    scope = _make_scope(f"/servers/{server_id}/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1"), (b"authorization", b"Bearer tok")])
    receive = _make_receive(body)
    send, messages = _make_send_collector()

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{},"id":1}'

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
        patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc,
    ):
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, receive, send)

        mock_post_rpc.assert_called_once()
        assert mock_post_rpc.call_args.kwargs["auth_context"]
        headers = mock_post_rpc.call_args.kwargs["headers"]
        # Authorization preserved for the CSRF bearer short-circuit.
        assert headers["authorization"] == "Bearer tok"

    await wrapper.shutdown()


@pytest.mark.asyncio
async def test_local_affinity_post_preserves_custom_auth_header(monkeypatch):
    """Owner-direct dispatch preserves the bearer under the CONFIGURED auth header.

    On ``AUTH_HEADER_NAME=X-MCP-Gateway-Auth`` the bearer rides that header and
    the CSRF short-circuit keys on it, so hardcoding ``authorization`` would drop it.
    """
    # Third-Party
    import meteorjson as orjson

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            pass

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_header_name", "X-MCP-Gateway-Auth")
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))
    monkeypatch.setattr(tr, "get_streamable_http_auth_context", lambda: {"email": "u@example.com"})

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    server_id = "abc-def-123-456"
    body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    scope = _make_scope(f"/servers/{server_id}/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1"), (b"x-mcp-gateway-auth", b"Bearer custom-tok")])
    receive = _make_receive(body)
    send, messages = _make_send_collector()

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")
    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{},"id":1}'

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
        patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc,
    ):
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, receive, send)

        mock_post_rpc.assert_called_once()
        headers = mock_post_rpc.call_args.kwargs["headers"]
        # Configured header preserved (lowercased); hardcoded "authorization" not used.
        assert headers["x-mcp-gateway-auth"] == "Bearer custom-tok"
        assert "authorization" not in headers

    await wrapper.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params_value,params_json",
    [
        ("null", b'{"jsonrpc":"2.0","method":"tools/list","params":null,"id":1}'),
        ("empty list", b'{"jsonrpc":"2.0","method":"tools/list","params":[],"id":1}'),
    ],
)
async def test_local_affinity_post_injects_server_id_with_non_dict_params(monkeypatch, params_value, params_json):
    """Test local-owner affinity POST handles non-dict params (null, list) gracefully.

    Mirrors the forwarded-branch test to ensure parity between both injection paths.
    """
    # Third-Party
    import meteorjson as orjson

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            pass

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    server_id = "abc-def-123-456"
    scope = _make_scope(f"/servers/{server_id}/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1")])
    receive = _make_receive(params_json)
    send, messages = _make_send_collector()

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{},"id":1}'

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
        patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc,
    ):
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, receive, send)

        mock_post_rpc.assert_called_once()
        posted_content = mock_post_rpc.call_args.kwargs["content"]
        posted_json = orjson.loads(posted_content)

        assert isinstance(posted_json["params"], dict), f"params should be dict, was {type(posted_json['params'])}"
        assert posted_json["params"]["server_id"] == server_id

    await wrapper.shutdown()


# ---------------------------------------------------------------------------
# Group 6: Session affinity owner forward (lines 1468-1523)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_affinity_forward_to_owner_worker(monkeypatch):
    """Test affinity forwards request to owner worker and returns response (lines 1478-1523)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-2")
    mock_pool.forward_to_owner = AsyncMock(
        return_value={
            "status": 200,
            "headers": {"content-type": "application/json"},
            "body": b'{"jsonrpc":"2.0","result":{}}',
        }
    )

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b'{"jsonrpc":"2.0"}'), send)

    await wrapper.shutdown()
    assert messages[0]["status"] == 200


@pytest.mark.asyncio
async def test_affinity_forward_to_owner_worker_multipart_body(monkeypatch):
    """Cover multipart body read loop for affinity forwarding to another worker (lines 1483-1491)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-2")
    mock_pool.forward_to_owner = AsyncMock(
        return_value={
            "status": 200,
            "headers": {"content-type": "application/json"},
            "body": b'{"jsonrpc":"2.0","result":{}}',
        }
    )

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    part1 = b'{"jsonrpc":"2.0","id":'
    part2 = b"1}"
    receive = _make_receive_sequence(
        [
            {"type": "http.unknown"},
            {"type": "http.request", "body": part1, "more_body": True},
            {"type": "http.request", "body": part2, "more_body": False},
        ]
    )

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, receive, send)

    await wrapper.shutdown()
    assert messages[0]["status"] == 200
    assert mock_pool.forward_to_owner.call_args.kwargs["body"] == part1 + part2


@pytest.mark.asyncio
async def test_affinity_forward_to_owner_propagates_encoded_auth_context(monkeypatch):
    """The sender encodes the live ``get_streamable_http_auth_context()`` result and passes it through ``forward_to_owner``.

    Without this, OAuth-enabled virtual servers and ``MCP_REQUIRE_AUTH=false``
    public-only mode would 401 after a cross-worker forward, because the owner
    would have nothing to reconstruct the edge-authenticated user from.
    """
    # First-Party
    from mcpgateway.auth_context import encode_internal_mcp_auth_context

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    # Stand-in for the authenticated identity the edge worker already established.
    edge_auth_ctx = {"email": "alice@example.com", "is_admin": False, "teams": ["t1"]}
    expected_encoded = encode_internal_mcp_auth_context(edge_auth_ctx)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_streamable_http_auth_context", lambda: edge_auth_ctx)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, _messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-auth")])

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-2")
    mock_pool.forward_to_owner = AsyncMock(
        return_value={
            "status": 200,
            "headers": {"content-type": "application/json"},
            "body": b'{"jsonrpc":"2.0","result":{}}',
        }
    )

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b'{"jsonrpc":"2.0"}'), send)

    await wrapper.shutdown()
    # auth_context kwarg is supplied and equals the encoded edge identity.
    assert mock_pool.forward_to_owner.call_args.kwargs["auth_context"] == expected_encoded


@pytest.mark.asyncio
async def test_affinity_forward_failure_falls_through(monkeypatch):
    """Test affinity forward failure falls through to local handling (line 1525-1527)."""

    sdk_called = False

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            nonlocal sdk_called
            sdk_called = True
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"sdk"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-2")
    mock_pool.forward_to_owner = AsyncMock(return_value=None)  # Forward failed

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b'{"jsonrpc":"2.0"}'), send)

    await wrapper.shutdown()
    assert sdk_called


@pytest.mark.asyncio
async def test_affinity_disconnect_during_body_read(monkeypatch):
    """Test affinity returns early when disconnect occurs during body read (line 1489-1490)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-2")

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive_disconnect(), send)

    await wrapper.shutdown()
    assert messages == []  # No response - early return


@pytest.mark.asyncio
async def test_stateful_delete_with_session_id_uses_deterministic_close(monkeypatch):
    """DELETE with session ID should use deterministic close path instead of SDK dispatch."""

    sdk_called = False

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            nonlocal sdk_called
            sdk_called = True

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._close_streamable_http_session",
        AsyncMock(return_value=(200, {"jsonrpc": "2.0", "result": {}})),
    )

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="DELETE", headers=[(b"mcp-session-id", b"sess-abc")])

    await wrapper.handle_streamable_http(scope, _make_receive(b""), send)

    await wrapper.shutdown()
    assert messages[0]["status"] == 200
    assert sdk_called is False


# ---------------------------------------------------------------------------
# Group 7: Local affinity POST (lines 1529-1609)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_affinity_post_routes_to_rpc(monkeypatch):
    """Test local affinity POST routes to /rpc (lines 1529-1601)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","method":"tools/list","id":1}'
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")  # We own it

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{}}'

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
        patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc,
    ):
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, _make_receive(body), send)

    await wrapper.shutdown()
    assert messages[0]["status"] == 200


@pytest.mark.asyncio
async def test_http_affinity_forwarded_path_dispatches_via_post_rpc_in_process(monkeypatch):
    """``[HTTP_AFFINITY_FORWARDED]`` re-entry also goes through ``post_rpc_in_process`` (PR #4987).

    When a worker receives a forwarded request (carrying
    ``x-forwarded-internally: true``), it re-enters the /rpc dispatch. Before
    PR #4987 that re-entry built its own ``httpx.AsyncClient`` and bounced
    back through the shared socket — splitting the session across yet
    another random worker. Routing through the helper keeps the dispatch
    in-process on the worker that already owns the session, closing the last
    remaining scatter point in the forward chain.
    """

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, _messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","method":"tools/list","id":1}'
    # x-forwarded-internally: true triggers the [HTTP_AFFINITY_FORWARDED] re-entry branch.
    # Use a server-less path so the handler doesn't try to validate server_id against the (un-initialised) DB.
    scope = _make_scope(
        "/mcp",
        method="POST",
        headers=[
            (b"mcp-session-id", b"sess-fwd"),
            (b"x-forwarded-internally", b"true"),
            (b"authorization", b"Bearer original-jwt"),
            (b"x-context-forge-gateway-id", b"gateway-selected"),
        ],
    )

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{}}'

    mock_post_rpc = AsyncMock(return_value=mock_response)

    with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process", mock_post_rpc):
        await wrapper.handle_streamable_http(scope, _make_receive(body), send)

    await wrapper.shutdown()
    mock_post_rpc.assert_awaited_once()
    sent_headers = mock_post_rpc.await_args.kwargs["headers"]
    assert sent_headers["x-forwarded-internally"] == "true"
    assert sent_headers["x-mcp-session-id"] == "sess-fwd"
    assert sent_headers["authorization"] == "Bearer original-jwt"
    assert sent_headers["x-context-forge-gateway-id"] == "gateway-selected"


@pytest.mark.asyncio
async def test_local_affinity_post_denies_non_owner_session_access(monkeypatch):
    """Local affinity /rpc routing must deny cross-user stateful session replay."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access", AsyncMock(return_value=(False, 403, "Session access denied")))

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","method":"ping","id":"x2"}'
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
        patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc,
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(body), send)

        mock_post_rpc.assert_not_awaited()

    await wrapper.shutdown()
    assert messages[0]["status"] == 403


@pytest.mark.asyncio
async def test_local_affinity_post_routes_to_rpc_multipart_and_auth_header(monkeypatch):
    """Cover multipart body read + Authorization header copy for local affinity routing (lines 1536-1573)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="POST",
        headers=[
            (b"mcp-session-id", b"sess-abc"),
            (b"authorization", b"Bearer abc"),
        ],
    )

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")  # We own it

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"jsonrpc":"2.0","result":{}}'

    part1 = b'{"jsonrpc":"2.0","method":"tools/l'
    part2 = b'ist","id":1}'
    receive = _make_receive_sequence(
        [
            {"type": "http.unknown"},
            {"type": "http.request", "body": part1, "more_body": True},
            {"type": "http.request", "body": part2, "more_body": False},
        ]
    )

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
        patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc,
    ):
        mock_post_rpc.return_value = mock_response

        await wrapper.handle_streamable_http(scope, receive, send)

    await wrapper.shutdown()
    assert messages[0]["status"] == 200
    assert mock_post_rpc.call_args.kwargs["headers"]["authorization"] == "Bearer abc"


@pytest.mark.asyncio
async def test_local_affinity_disconnect_during_body_read(monkeypatch):
    """Cover disconnect branch during local affinity body read (lines 1542-1543)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")  # We own it

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive_disconnect(), send)

    await wrapper.shutdown()
    assert messages == []  # No response - early return


@pytest.mark.asyncio
async def test_local_affinity_post_empty_body_returns_202(monkeypatch):
    """Test local affinity POST with empty body returns 202 (line 1546-1550)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)

    await wrapper.shutdown()
    assert messages[0]["status"] == 202


@pytest.mark.asyncio
async def test_local_affinity_post_notification_returns_202(monkeypatch):
    """Test local affinity POST with notification returns 202 (line 1559-1563)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Should not reach SDK")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(body), send)

    await wrapper.shutdown()
    assert messages[0]["status"] == 202


@pytest.mark.asyncio
async def test_local_affinity_post_exception_falls_through(monkeypatch):
    """Test local affinity POST httpx exception falls through to SDK (line 1602-1604)."""

    sdk_called = False

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            nonlocal sdk_called
            sdk_called = True
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"sdk"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","method":"tools/list","id":1}'
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
        patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc,
    ):
        mock_post_rpc.side_effect = Exception("httpx fail")

        await wrapper.handle_streamable_http(scope, _make_receive(body), send)

    await wrapper.shutdown()
    assert sdk_called


@pytest.mark.asyncio
async def test_local_affinity_runtime_error_falls_through(monkeypatch):
    """Test local affinity RuntimeError (pool not init) falls through (line 1606-1608)."""

    sdk_called = False

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            nonlocal sdk_called
            sdk_called = True
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"sdk"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", side_effect=RuntimeError("not init")),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b'{"jsonrpc":"2.0"}'), send)

    await wrapper.shutdown()
    assert sdk_called


@pytest.mark.asyncio
async def test_local_affinity_generic_exception_falls_through(monkeypatch):
    """Test local affinity generic Exception falls through (line 1609-1610)."""

    sdk_called = False

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            nonlocal sdk_called
            sdk_called = True
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"sdk"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-abc")])

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", side_effect=ValueError("generic err")),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b'{"jsonrpc":"2.0"}'), send)

    await wrapper.shutdown()
    assert sdk_called


# ---------------------------------------------------------------------------
# Group 8: send_with_capture + registration (lines 1634-1673)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_with_capture_registers_session(monkeypatch):
    """Test send_with_capture captures session ID and registers ownership (lines 1634-1669)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            # Simulate SDK returning a session ID in response headers
            await send_func(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"mcp-session-id", b"new-session-id")],
                }
            )
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[])

    mock_pool = MagicMock()
    mock_pool.register_session_owner = AsyncMock()

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)

    await wrapper.shutdown()
    mock_pool.register_session_owner.assert_called_once_with("new-session-id")


@pytest.mark.asyncio
async def test_send_with_capture_str_headers_and_non_matching_header(monkeypatch):
    """send_with_capture should handle str headers and skip non-matching names (lines 1636-1642)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            # Header names/values provided as strings (not bytes) + a non-matching header first
            await send_func(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [("x-other", "1"), ("mcp-session-id", "new-session-id")],
                }
            )
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, _messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[])

    mock_pool = MagicMock()
    mock_pool.register_session_owner = AsyncMock()

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)

    await wrapper.shutdown()
    mock_pool.register_session_owner.assert_called_once_with("new-session-id")


@pytest.mark.asyncio
async def test_send_with_capture_registration_failure_logged(monkeypatch, caplog):
    """Test registration failure is logged but doesn't break request (lines 1667-1669)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            await send_func(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"mcp-session-id", b"new-session-id")],
                }
            )
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[])

    mock_pool = MagicMock()
    mock_pool.register_session_owner = AsyncMock(side_effect=Exception("redis down"))

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)

    await wrapper.shutdown()
    assert "Failed to register session ownership" in caplog.text


@pytest.mark.asyncio
async def test_send_with_capture_no_session_id_no_registration(monkeypatch):
    """Test no registration when no session ID in response (lines 1656-1658)."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            # No mcp-session-id in response headers
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[])

    mock_pool = MagicMock()
    mock_pool.register_session_owner = AsyncMock()

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)

    await wrapper.shutdown()
    mock_pool.register_session_owner.assert_not_called()


@pytest.mark.asyncio
async def test_send_with_capture_claims_owner_for_new_session(monkeypatch):
    """Captured server-emitted session IDs must be bound to the authenticated principal."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            await send_func(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"mcp-session-id", b"new-session-id")],
                }
            )
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._claim_streamable_session_owner", AsyncMock(return_value="dev@example.com"))

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, _messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[])

    mock_pool = MagicMock()
    mock_pool.register_session_owner = AsyncMock()

    with patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool):
        with patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"):
            token = tr.user_context_var.set(
                {
                    "email": "dev@example.com",
                    "teams": ["team-1"],
                    "is_authenticated": True,
                    "is_admin": False,
                }
            )
            try:
                await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
            finally:
                tr.user_context_var.reset(token)

    await wrapper.shutdown()
    tr._claim_streamable_session_owner.assert_awaited_once_with("new-session-id", "dev@example.com")
    mock_pool.register_session_owner.assert_called_once_with("new-session-id")


@pytest.mark.asyncio
async def test_send_with_capture_claims_owner_when_affinity_disabled(monkeypatch):
    """Stateful session ownership must be captured even without multi-worker affinity."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            await send_func(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"mcp-session-id", b"new-session-id")],
                }
            )
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._claim_streamable_session_owner", AsyncMock(return_value="dev@example.com"))

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, _messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[])
    token = tr.user_context_var.set(
        {
            "email": "dev@example.com",
            "teams": ["team-1"],
            "is_authenticated": True,
            "is_admin": False,
        }
    )
    try:
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    finally:
        tr.user_context_var.reset(token)
        await wrapper.shutdown()

    tr._claim_streamable_session_owner.assert_awaited_once_with("new-session-id", "dev@example.com")


@pytest.mark.asyncio
async def test_send_with_capture_does_not_register_denied_client_supplied_session(monkeypatch):
    """Client-supplied session IDs must not become owned when access is denied."""

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            await send_func({"type": "http.response.start", "status": 404, "headers": []})
            await send_func({"type": "http.response.body", "body": b"not found"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access", AsyncMock(return_value=(False, 404, "Session not found")))

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, _messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"attacker-sid")])

    mock_pool = MagicMock()
    mock_pool.register_session_owner = AsyncMock()

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"),
        patch("mcpgateway.services.session_affinity.SessionAffinity") as mock_session_class,
    ):
        mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)
        await wrapper.handle_streamable_http(scope, _make_receive(b'{"jsonrpc":"2.0","method":"ping","id":"x3"}'), send)

    await wrapper.shutdown()
    mock_pool.register_session_owner.assert_not_called()


@pytest.mark.asyncio
async def test_handle_streamable_http_closed_resource_error_swallowed(monkeypatch):
    """ClosedResourceError from session manager should be swallowed as a normal disconnect (line 1673)."""
    # Third-Party
    import anyio

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise anyio.ClosedResourceError

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    # Keep affinity disabled for a minimal test that targets the exception handler.
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[])

    await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
    await wrapper.shutdown()

    assert messages == []


# ---------------------------------------------------------------------------
# Group 9: Auth session token resolution (lines 1771-1780)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auth_session_token_admin_bypass(monkeypatch):
    """Test session token with is_admin gets teams=None (admin bypass) (line 1771-1772)."""

    async def fake_verify(token):
        return {
            "sub": "admin@example.com",
            "token_use": "session",
            "is_admin": True,
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer session-tok")])
    sent = []

    async def send(msg):
        sent.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is True

    user_ctx = tr.user_context_var.get()
    assert user_ctx["teams"] is None  # Admin bypass
    assert user_ctx["is_admin"] is True


@pytest.mark.asyncio
async def test_auth_session_token_resolves_teams_from_db(monkeypatch):
    """Test session token resolves teams from DB for non-admin user (line 1773-1778)."""

    async def fake_verify(token):
        return {
            "sub": "user@example.com",
            "token_use": "session",
            "is_admin": False,
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    mock_resolve = AsyncMock(return_value=["team-a", "team-b"])

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer session-tok")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch("mcpgateway.auth.resolve_session_teams", mock_resolve),
        patch("mcpgateway.cache.auth_cache.get_auth_cache") as mock_get_cache,
    ):
        mock_auth_cache = MagicMock()
        mock_auth_cache.get_team_membership_valid_sync.return_value = True
        mock_get_cache.return_value = mock_auth_cache
        result = await streamable_http_auth(scope, None, send)

    assert result is True
    user_ctx = tr.user_context_var.get()
    assert user_ctx["teams"] == ["team-a", "team-b"]
    expected_payload = {"sub": "user@example.com", "token_use": "session", "is_admin": False}
    mock_resolve.assert_called_once_with(expected_payload, "user@example.com", {"is_admin": False})


@pytest.mark.asyncio
async def test_auth_session_token_no_email_public_only(monkeypatch):
    """Test session token without email gets public-only access (line 1779-1780)."""

    async def fake_verify(token):
        return {
            "token_use": "session",
            "is_admin": False,
            # No sub, no email
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer session-tok")])
    sent = []

    async def send(msg):
        sent.append(msg)

    result = await streamable_http_auth(scope, None, send)
    assert result is True

    user_ctx = tr.user_context_var.get()
    assert user_ctx["teams"] == []  # Public-only


@pytest.mark.asyncio
async def test_streamable_http_auth_verify_credentials_non_dict_payload(monkeypatch):
    """If verify_credentials returns a non-dict payload and no proxy user is present, auth should still pass (line 1867->1913)."""
    # Force standard JWT flow (no trusted proxy short-circuit)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_client_auth_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth", False)

    async def fake_verify(token):
        return "ok"  # non-dict payload

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer good-token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    assert await streamable_http_auth(scope, None, send) is True
    assert sent == []


@pytest.mark.asyncio
async def test_streamable_http_auth_rejects_revoked_jwt(monkeypatch):
    """Revoked JWTs should be rejected before user context is populated."""

    async def fake_verify(_token):
        return {
            "sub": "user@example.com",
            "jti": "revoked-jti",
            "teams": ["team-a"],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with patch("mcpgateway.auth._check_token_revoked_sync", return_value=True):
        result = await streamable_http_auth(scope, None, send)

    assert result is False
    assert any(m.get("type") == "http.response.start" and m.get("status") == 401 for m in sent)


@pytest.mark.asyncio
async def test_streamable_http_auth_uses_cached_auth_context(monkeypatch):
    """Cached MCP auth context should bypass per-request revocation and user lookups."""

    # First-Party
    from mcpgateway.cache.auth_cache import auth_cache, CachedAuthContext

    async def fake_verify(_token):
        return {
            "sub": "cached@example.com",
            "jti": "cached-jti",
            "token_use": "api",
            "teams": [],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch.object(
            auth_cache,
            "get_auth_context",
            AsyncMock(
                return_value=CachedAuthContext(
                    user={
                        "email": "cached@example.com",
                        "is_admin": False,
                        "is_active": True,
                    },
                    personal_team_id=None,
                    is_token_revoked=False,
                )
            ),
        ),
        patch("mcpgateway.auth._check_token_revoked_sync", side_effect=AssertionError("should not be called")),
        patch("mcpgateway.auth._get_user_by_email_sync", side_effect=AssertionError("should not be called")),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is True
    assert sent == []
    assert tr.user_context_var.get()["email"] == "cached@example.com"


@pytest.mark.asyncio
async def test_streamable_http_auth_rejects_revoked_cached_auth_context(monkeypatch):
    """Cached revoked auth context should reject before touching the DB helpers."""

    # First-Party
    from mcpgateway.cache.auth_cache import auth_cache, CachedAuthContext

    async def fake_verify(_token):
        return {
            "sub": "cached@example.com",
            "jti": "cached-jti",
            "token_use": "api",
            "teams": [],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch.object(
            auth_cache,
            "get_auth_context",
            AsyncMock(
                return_value=CachedAuthContext(
                    user={
                        "email": "cached@example.com",
                        "is_admin": False,
                        "is_active": True,
                    },
                    personal_team_id=None,
                    is_token_revoked=True,
                )
            ),
        ),
        patch("mcpgateway.auth._check_token_revoked_sync", side_effect=AssertionError("should not be called")),
        patch("mcpgateway.auth._get_user_by_email_sync", side_effect=AssertionError("should not be called")),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is False
    assert any(m.get("type") == "http.response.start" and m.get("status") == 401 for m in sent)


@pytest.mark.asyncio
async def test_streamable_http_auth_rejects_inactive_cached_auth_context(monkeypatch):
    """Cached inactive auth context should reject before touching the DB helpers."""

    # First-Party
    from mcpgateway.cache.auth_cache import auth_cache, CachedAuthContext

    async def fake_verify(_token):
        return {
            "sub": "cached@example.com",
            "jti": "cached-jti",
            "token_use": "api",
            "teams": [],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch.object(
            auth_cache,
            "get_auth_context",
            AsyncMock(
                return_value=CachedAuthContext(
                    user={
                        "email": "cached@example.com",
                        "is_admin": False,
                        "is_active": False,
                    },
                    personal_team_id=None,
                    is_token_revoked=False,
                )
            ),
        ),
        patch("mcpgateway.auth._check_token_revoked_sync", side_effect=AssertionError("should not be called")),
        patch("mcpgateway.auth._get_user_by_email_sync", side_effect=AssertionError("should not be called")),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is False
    assert any(m.get("type") == "http.response.start" and m.get("status") == 401 for m in sent)


@pytest.mark.asyncio
async def test_streamable_http_auth_uses_batched_auth_context(monkeypatch):
    """MCP auth should use the existing batched auth lookup before per-query fallbacks."""

    # First-Party
    from mcpgateway.cache.auth_cache import auth_cache

    async def fake_verify(_token):
        return {
            "sub": "batched@example.com",
            "jti": "batched-jti",
            "token_use": "api",
            "teams": [],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch.object(auth_cache, "get_auth_context", AsyncMock(return_value=None)),
        patch.object(auth_cache, "set_auth_context", AsyncMock()) as mock_set_auth_context,
        patch(
            "mcpgateway.auth._get_auth_context_batched_sync",
            return_value={
                "user": {
                    "email": "batched@example.com",
                    "is_admin": False,
                    "is_active": True,
                },
                "personal_team_id": None,
                "is_token_revoked": False,
                "team_ids": [],
            },
        ),
        patch("mcpgateway.auth._check_token_revoked_sync", side_effect=AssertionError("should not be called")),
        patch("mcpgateway.auth._get_user_by_email_sync", side_effect=AssertionError("should not be called")),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is True
    assert sent == []
    mock_set_auth_context.assert_awaited_once()
    assert tr.user_context_var.get()["email"] == "batched@example.com"


@pytest.mark.asyncio
async def test_streamable_http_auth_rejects_revoked_batched_auth_context(monkeypatch):
    """Batched MCP auth lookup should reject revoked tokens before individual DB fallbacks."""

    # First-Party
    from mcpgateway.cache.auth_cache import auth_cache

    async def fake_verify(_token):
        return {
            "sub": "batched@example.com",
            "jti": "batched-jti",
            "token_use": "api",
            "teams": [],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch.object(auth_cache, "get_auth_context", AsyncMock(return_value=None)),
        patch(
            "mcpgateway.auth._get_auth_context_batched_sync",
            return_value={
                "user": {
                    "email": "batched@example.com",
                    "is_admin": False,
                    "is_active": True,
                },
                "personal_team_id": None,
                "is_token_revoked": True,
                "team_ids": [],
            },
        ),
        patch("mcpgateway.auth._check_token_revoked_sync", side_effect=AssertionError("should not be called")),
        patch("mcpgateway.auth._get_user_by_email_sync", side_effect=AssertionError("should not be called")),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is False
    assert any(m.get("type") == "http.response.start" and m.get("status") == 401 for m in sent)


@pytest.mark.asyncio
async def test_streamable_http_auth_rejects_inactive_batched_auth_context(monkeypatch):
    """Batched MCP auth lookup should reject inactive users before individual DB fallbacks."""

    # First-Party
    from mcpgateway.cache.auth_cache import auth_cache

    async def fake_verify(_token):
        return {
            "sub": "batched@example.com",
            "jti": "batched-jti",
            "token_use": "api",
            "teams": [],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch.object(auth_cache, "get_auth_context", AsyncMock(return_value=None)),
        patch(
            "mcpgateway.auth._get_auth_context_batched_sync",
            return_value={
                "user": {
                    "email": "batched@example.com",
                    "is_admin": False,
                    "is_active": False,
                },
                "personal_team_id": None,
                "is_token_revoked": False,
                "team_ids": [],
            },
        ),
        patch("mcpgateway.auth._check_token_revoked_sync", side_effect=AssertionError("should not be called")),
        patch("mcpgateway.auth._get_user_by_email_sync", side_effect=AssertionError("should not be called")),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is False
    assert any(m.get("type") == "http.response.start" and m.get("status") == 401 for m in sent)


@pytest.mark.asyncio
async def test_streamable_http_auth_rejects_inactive_user(monkeypatch):
    """Inactive users should be rejected after JWT validation."""

    async def fake_verify(_token):
        return {
            "sub": "disabled@example.com",
            "jti": "active-jti",
            "teams": ["team-a"],
        }

    disabled_user = MagicMock()
    disabled_user.is_active = False

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch("mcpgateway.auth._check_token_revoked_sync", return_value=False),
        patch("mcpgateway.auth._get_user_by_email_sync", return_value=disabled_user),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is False
    assert any(m.get("type") == "http.response.start" and m.get("status") == 401 for m in sent)


@pytest.mark.asyncio
async def test_streamable_http_auth_rejects_session_issued_before_password_change(monkeypatch):
    """Session tokens older than password_changed_at are rejected on the fallback lookup path."""
    changed_at = datetime.now(timezone.utc)

    async def fake_verify(_token):
        return {
            "sub": "stale@example.com",
            "jti": "stale-jti",
            "token_use": "session",
            "iat": int(changed_at.timestamp()) - 60,
            "teams": [],
        }

    stale_user = MagicMock()
    stale_user.is_active = True
    stale_user.password_changed_at = changed_at

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch("mcpgateway.auth._check_token_revoked_sync", return_value=False),
        patch("mcpgateway.auth._get_user_by_email_sync", return_value=stale_user),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is False
    assert any(m.get("type") == "http.response.start" and m.get("status") == 401 for m in sent)
    assert any(b"Token has been revoked" in m.get("body", b"") for m in sent)


@pytest.mark.asyncio
async def test_streamable_http_auth_revocation_check_exception_fails_open(monkeypatch):
    """Revocation-check backend failures should fail open and allow the request."""

    async def fake_verify(_token):
        return {
            "sub": "user@example.com",
            "jti": "jti-1",
            # Keep public-only to avoid team-membership DB checks; this test targets
            # revocation-check failure behavior only.
            "teams": [],
        }

    active_user = MagicMock()
    active_user.is_active = True

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch("mcpgateway.auth._check_token_revoked_sync", side_effect=RuntimeError("db unavailable")),
        patch("mcpgateway.auth._get_user_by_email_sync", return_value=active_user),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is True
    assert sent == []


@pytest.mark.asyncio
async def test_streamable_http_auth_rejects_missing_user_when_required(monkeypatch):
    """When require_user_in_db is enabled, unknown users should be rejected."""

    async def fake_verify(_token):
        return {
            "sub": "missing@example.com",
            "jti": "ok-jti",
            "teams": ["team-a"],
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.require_user_in_db", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.platform_admin_email", "admin@example.com")

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    with (
        patch("mcpgateway.auth._check_token_revoked_sync", return_value=False),
        patch("mcpgateway.auth._get_user_by_email_sync", return_value=None),
    ):
        result = await streamable_http_auth(scope, None, send)

    assert result is False
    assert any(m.get("type") == "http.response.start" and m.get("status") == 401 for m in sent)
    assert any(m.get("type") == "http.response.body" and b"User not found in database" in m.get("body", b"") for m in sent)


# ---------------------------------------------------------------------------
# Proxy function tests - comprehensive coverage for direct_proxy mode
# ---------------------------------------------------------------------------


class TestProxyFunctions:
    """Test suite for proxy functions (_proxy_list_tools_to_gateway, _proxy_list_resources_to_gateway, _proxy_read_resource_to_gateway)."""

    @pytest.mark.asyncio
    async def test_proxy_list_tools_success(self):
        """Test successful proxy of list_tools to remote gateway."""
        # Mock gateway
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-123"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_token = "remote-token"

        # Mock MCP SDK response
        mock_tool = MagicMock()
        mock_tool.name = "test_tool"
        mock_tool.description = "Test tool"
        mock_tool.input_schema = {"type": "object"}

        mock_result = MagicMock()
        mock_result.tools = [mock_tool]

        # Mock mcp_proxy_client
        mock_session = AsyncMock()
        mock_session.list_tools = AsyncMock(return_value=mock_result)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", return_value=mock_session):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={"Authorization": "Bearer remote-token"}):
                    result = await tr._proxy_list_tools_to_gateway(mock_gateway, {}, {}, None)

        assert len(result) == 1
        assert result[0].name == "test_tool"
        mock_session.list_tools.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.skip(reason="streamablehttp_client replaced by mcp_proxy_client in MCP v2 migration")
    async def test_proxy_list_tools_filters_protocol_app_only_tools(self, monkeypatch):
        """Direct-proxy tools/list should hide upstream app-only MCP Apps helpers."""
        monkeypatch.setattr("mcpgateway.services.mcp_apps.settings.mcpgateway_mcp_apps_enabled", True)
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-123"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None

        model_tool = MagicMock()
        model_tool.name = "open_widget"
        model_tool.meta = {"ui": {"audience": ["model"]}}
        app_tool = MagicMock()
        app_tool.name = "widget_helper"
        app_tool.meta = {"ui": {"audience": ["app"]}}
        mock_result = MagicMock()
        mock_result.tools = [model_tool, app_tool]

        mock_session = AsyncMock()
        mock_session.list_tools = AsyncMock(return_value=mock_result)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        @asynccontextmanager
        async def mock_client(*args, **kwargs):
            yield (None, None, lambda: "session-id")

        with patch("mcpgateway.transports.streamablehttp_transport.streamablehttp_client", mock_client):
            with patch("mcpgateway.transports.streamablehttp_transport.ClientSession", return_value=mock_session):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    result = await tr._proxy_list_tools_to_gateway(mock_gateway, {}, {}, None)

        assert [tool.name for tool in result] == ["open_widget"]

    @pytest.mark.asyncio
    async def test_proxy_list_tools_with_meta(self):
        """Test proxy list_tools forwards _meta to remote gateway."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-123"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None

        mock_result = MagicMock()
        mock_result.tools = []

        mock_session = AsyncMock()
        mock_session.list_tools = AsyncMock(return_value=mock_result)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        meta_data = {"request_id": "req-123"}

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", return_value=mock_session):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    await tr._proxy_list_tools_to_gateway(mock_gateway, {}, {}, meta_data)

        # Verify list_tools was called with meta kwarg
        call_args = mock_session.list_tools.call_args
        assert call_args is not None
        meta = call_args.kwargs.get("meta")
        assert meta is not None
        assert meta == meta_data

    @pytest.mark.asyncio
    async def test_proxy_list_tools_with_passthrough_headers(self):
        """Test proxy list_tools forwards passthrough headers via compute_passthrough_headers_cached."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-123"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = ["X-Custom-Header", "X-Request-ID"]
        mock_gateway.auth_type = "bearer"

        request_headers = {
            "x-custom-header": "custom-value",
            "x-request-id": "req-456",
            "x-ignored": "ignored-value",
        }

        mock_result = MagicMock()
        mock_result.tools = []

        mock_session = AsyncMock()
        mock_session.list_tools = AsyncMock(return_value=mock_result)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        captured_headers = {}

        def _return_mock_session_with_header_capture(*_args, **_kwargs):
            """Return mock_session while capturing headers from mcp_proxy_client call."""
            captured_headers.update(_kwargs.get("headers", {}) or {})
            return mock_session

        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=_return_mock_session_with_header_capture):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal", return_value=mock_db):
                        with patch("mcpgateway.transports.streamablehttp_transport.global_config_cache") as mock_cache:
                            mock_cache.get_passthrough_headers.return_value = ["X-Custom-Header", "X-Request-ID"]
                            with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                                mock_settings.default_passthrough_headers = []
                                mock_settings.mcpgateway_direct_proxy_timeout = 30
                                with patch("mcpgateway.utils.passthrough_headers.settings") as mock_ph_settings:
                                    mock_ph_settings.max_header_value_length = 4096
                                    mock_ph_settings.enable_header_passthrough = True
                                    mock_ph_settings.enable_overwrite_base_headers = False
                                    await tr._proxy_list_tools_to_gateway(mock_gateway, request_headers, {}, None)

        # Verify compute_passthrough_headers_cached forwarded the headers
        assert "X-Custom-Header" in captured_headers
        assert captured_headers["X-Custom-Header"] == "custom-value"
        assert "X-Request-ID" in captured_headers
        assert captured_headers["X-Request-ID"] == "req-456"

    @pytest.mark.asyncio
    async def test_proxy_list_tools_exception_returns_empty(self):
        """Test proxy list_tools returns empty list on exception."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-123"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=Exception("Connection failed")):
            with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                result = await tr._proxy_list_tools_to_gateway(mock_gateway, {}, {}, None)

        assert result == []

    @pytest.mark.asyncio
    async def test_proxy_list_resources_success(self):
        """Test successful proxy of list_resources to remote gateway."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-456"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None

        mock_resource = MagicMock()
        mock_resource.uri = "file:///test.txt"
        mock_resource.name = "test.txt"
        mock_resource.description = "Test file"
        mock_resource.mime_type = "text/plain"

        mock_result = MagicMock()
        mock_result.resources = [mock_resource]

        mock_session = AsyncMock()
        mock_session.list_resources = AsyncMock(return_value=mock_result)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", return_value=mock_session):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    result = await tr._proxy_list_resources_to_gateway(mock_gateway, {}, {}, None)

        assert len(result) == 1
        assert result[0].uri == "file:///test.txt"
        mock_session.list_resources.assert_called_once()

    @pytest.mark.asyncio
    async def test_proxy_list_resources_with_passthrough_headers(self):
        """Test proxy list_resources forwards passthrough headers via compute_passthrough_headers_cached."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-456"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = ["X-Tenant-ID", "X-Request-ID"]
        mock_gateway.auth_type = "bearer"

        request_headers = {
            "x-tenant-id": "tenant-abc",
            "x-request-id": "req-789",
            "x-ignored": "ignored-value",
        }

        mock_result = MagicMock()
        mock_result.resources = []

        mock_session = AsyncMock()
        mock_session.list_resources = AsyncMock(return_value=mock_result)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        captured_headers = {}

        def _return_mock_session_with_header_capture(*_args, **_kwargs):
            """Return mock_session while capturing headers from mcp_proxy_client call."""
            captured_headers.update(_kwargs.get("headers", {}) or {})
            return mock_session

        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=_return_mock_session_with_header_capture):
                            with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                                mock_settings.default_passthrough_headers = []
                                mock_settings.mcpgateway_direct_proxy_timeout = 30
                                with patch("mcpgateway.utils.passthrough_headers.settings") as mock_ph_settings:
                                    mock_ph_settings.max_header_value_length = 4096
                                    mock_ph_settings.enable_header_passthrough = True
                                    mock_ph_settings.enable_overwrite_base_headers = False
                                    await tr._proxy_list_resources_to_gateway(mock_gateway, request_headers, {}, None)

        # Verify compute_passthrough_headers_cached forwarded the headers
        assert "X-Tenant-ID" in captured_headers
        assert captured_headers["X-Tenant-ID"] == "tenant-abc"
        assert "X-Request-ID" in captured_headers
        assert captured_headers["X-Request-ID"] == "req-789"

    @pytest.mark.asyncio
    async def test_proxy_list_resources_with_meta(self):
        """Test proxy list_resources forwards _meta to remote gateway."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-456"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None

        mock_result = MagicMock()
        mock_result.resources = []

        mock_session = AsyncMock()
        mock_session.list_resources = AsyncMock(return_value=mock_result)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        meta_data = {"trace_id": "trace-789"}

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", return_value=mock_session):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    await tr._proxy_list_resources_to_gateway(mock_gateway, {}, {}, meta_data)

        # Verify list_resources was called with meta kwarg
        call_args = mock_session.list_resources.call_args
        assert call_args is not None
        meta = call_args.kwargs.get("meta")
        assert meta is not None
        assert meta == meta_data

    @pytest.mark.asyncio
    async def test_proxy_list_resources_exception_returns_empty(self):
        """Test proxy list_resources returns empty list on exception."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-456"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=Exception("Network error")):
            with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                result = await tr._proxy_list_resources_to_gateway(mock_gateway, {}, {}, None)

        assert result == []

    @pytest.mark.asyncio
    async def test_proxy_read_resource_success_text(self):
        """Test successful proxy of read_resource returning text content."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-789"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None

        mock_content = MagicMock()
        mock_content.text = "File content here"

        mock_result = MagicMock()
        mock_result.contents = [mock_content]

        mock_session = AsyncMock()
        mock_session.read_resource = AsyncMock(return_value=mock_result)
        mock_session.session = mock_session  # the helper reads through the low-level session
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        # Mock request_headers_var
        tr.request_headers_var.set({})

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", return_value=mock_session):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    result = await tr._proxy_read_resource_to_gateway(mock_gateway, "file:///test.txt", {}, None)

        assert len(result) == 1
        assert result[0].text == "File content here"
        mock_session.read_resource.assert_called_once()

    @pytest.mark.asyncio
    async def test_proxy_read_resource_records_the_upstream_cache_directive(self):
        """The header-based direct proxy keeps the upstream's ttlMs for the read adapter, scope private."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-789"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None
        mock_result = MagicMock()
        mock_result.contents = [MagicMock(text="File content here")]
        mock_result.ttl_ms = 60_000
        mock_result.cache_scope = "public"
        mock_session = AsyncMock()
        mock_session.read_resource = AsyncMock(return_value=mock_result)
        mock_session.session = mock_session  # the helper reads through the low-level session
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        tr.request_headers_var.set({})
        tr.upstream_read_cache_var.set(None)

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", return_value=mock_session):
            with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                result = await tr._proxy_read_resource_to_gateway(mock_gateway, "file:///test.txt", {}, None)

        assert len(result) == 1
        assert tr.upstream_read_cache_var.get() == {"ttl_ms": 60_000, "cache_scope": "private"}

    @pytest.mark.asyncio
    async def test_proxy_read_resource_with_meta(self):
        """Test proxy read_resource forwards _meta using send_request."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-789"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None

        mock_content = MagicMock()
        mock_content.text = "Content"

        mock_result = MagicMock()
        mock_result.contents = [mock_content]

        mock_session = AsyncMock()
        mock_session.read_resource = AsyncMock(return_value=mock_result)
        mock_session.send_request = AsyncMock(return_value=mock_result)  # _meta goes through send_request
        mock_session.session = mock_session  # the helper reads through the low-level session
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        meta_data = {"correlation_id": "corr-999"}
        tr.request_headers_var.set({})

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", return_value=mock_session):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    result = await tr._proxy_read_resource_to_gateway(mock_gateway, "file:///test.txt", {}, meta_data)

        assert len(result) == 1
        # Verify read_resource was called with meta kwarg
        request = mock_session.send_request.call_args[0][0]
        assert request.params.uri == "file:///test.txt"
        assert request.params.meta == meta_data

    @pytest.mark.asyncio
    async def test_proxy_read_resource_forwards_gateway_id_header(self):
        """Test proxy read_resource forwards X-Context-Forge-Gateway-Id header."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-789"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None

        mock_result = MagicMock()
        mock_result.contents = []

        mock_session = AsyncMock()
        mock_session.read_resource = AsyncMock(return_value=mock_result)
        mock_session.session = mock_session  # the helper reads through the low-level session
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        # Set request headers with gateway ID
        tr.request_headers_var.set({"x-context-forge-gateway-id": "original-gw-id"})

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", return_value=mock_session):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    await tr._proxy_read_resource_to_gateway(mock_gateway, "file:///test.txt", {}, None)

    @pytest.mark.asyncio
    async def test_proxy_read_resource_with_passthrough_headers(self):
        """Test proxy read_resource forwards passthrough headers via compute_passthrough_headers_cached."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-789"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = ["X-Tenant-ID"]
        mock_gateway.auth_type = "bearer"

        mock_result = MagicMock()
        mock_result.contents = []

        mock_session = AsyncMock()
        mock_session.read_resource = AsyncMock(return_value=mock_result)
        mock_session.session = mock_session  # the helper reads through the low-level session
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)

        captured_headers = {}

        def _return_mock_session_with_header_capture(*_args, **_kwargs):
            """Return mock_session while capturing headers from mcp_proxy_client call."""
            captured_headers.update(_kwargs.get("headers", {}) or {})
            return mock_session

        tr.request_headers_var.set({"x-tenant-id": "tenant-123"})

        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=_return_mock_session_with_header_capture):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal", return_value=mock_db):
                        with patch("mcpgateway.transports.streamablehttp_transport.global_config_cache") as mock_cache:
                            mock_cache.get_passthrough_headers.return_value = ["X-Tenant-ID"]
                            with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                                mock_settings.default_passthrough_headers = []
                                mock_settings.mcpgateway_direct_proxy_timeout = 30
                                with patch("mcpgateway.utils.passthrough_headers.settings") as mock_ph_settings:
                                    mock_ph_settings.max_header_value_length = 4096
                                    mock_ph_settings.enable_header_passthrough = True
                                    mock_ph_settings.enable_overwrite_base_headers = False
                                    await tr._proxy_read_resource_to_gateway(mock_gateway, "file:///test.txt", {}, None)

        # Verify compute_passthrough_headers_cached forwarded the headers
        assert "X-Tenant-ID" in captured_headers
        assert captured_headers["X-Tenant-ID"] == "tenant-123"

    @pytest.mark.asyncio
    async def test_proxy_read_resource_exception_returns_empty(self):
        """Test proxy read_resource returns empty list on exception."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-789"
        mock_gateway.url = "http://remote-gateway.example.com/mcp"
        mock_gateway.passthrough_headers = None

        tr.request_headers_var.set({})

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=Exception("Timeout")):
            with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                result = await tr._proxy_read_resource_to_gateway(mock_gateway, "file:///test.txt", {}, None)

        assert result == []


# ---------------------------------------------------------------------------
# X-Upstream-Authorization rename tests for direct proxy paths (Issue #3643)
# ---------------------------------------------------------------------------


class TestProxyUpstreamAuthorizationRename:
    """Verify that X-Upstream-Authorization is renamed to Authorization in all direct proxy functions.

    Before the fix for #3643, the direct proxy functions used a manual header loop that
    skipped the X-Upstream-Authorization → Authorization rename. These tests ensure the
    rename happens correctly via compute_passthrough_headers_cached.
    """

    def _make_gateway(self, auth_type="one_time_auth", passthrough_headers=None):
        gw = MagicMock()
        gw.id = "gw-upstream"
        gw.url = "http://remote.example.com/mcp"
        gw.auth_type = auth_type
        gw.passthrough_headers = passthrough_headers
        return gw

    def _make_mocks(self, result_attr="tools", result_value=None):
        mock_result = MagicMock()
        setattr(mock_result, result_attr, result_value or [])
        mock_session = AsyncMock()
        if result_attr == "tools":
            mock_session.list_tools = AsyncMock(return_value=mock_result)
        elif result_attr == "resources":
            mock_session.list_resources = AsyncMock(return_value=mock_result)
        else:
            mock_session.read_resource = AsyncMock(return_value=mock_result)
        mock_session.session = mock_session  # the helper reads through the low-level session
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        return mock_session

    @pytest.mark.asyncio
    async def test_list_tools_renames_upstream_auth(self):
        """X-Upstream-Authorization is renamed to Authorization for tools/list."""
        gw = self._make_gateway()
        session = self._make_mocks("tools")
        request_headers = {"x-upstream-authorization": "Bearer upstream-token-123"}
        captured = {}

        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        def _return_session_with_header_capture(*_args, **_kwargs):
            """Return session mock while capturing headers from mcp_proxy_client call."""
            captured.update(_kwargs.get("headers", {}) or {})
            return session

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=_return_session_with_header_capture):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal", return_value=mock_db):
                        with patch("mcpgateway.transports.streamablehttp_transport.global_config_cache") as mock_cache:
                            mock_cache.get_passthrough_headers.return_value = []
                            with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                                mock_settings.default_passthrough_headers = []
                                mock_settings.mcpgateway_direct_proxy_timeout = 30
                                with patch("mcpgateway.utils.passthrough_headers.settings") as mock_ph_settings:
                                    mock_ph_settings.max_header_value_length = 4096
                                    mock_ph_settings.enable_header_passthrough = False
                                    mock_ph_settings.enable_overwrite_base_headers = False
                                    await tr._proxy_list_tools_to_gateway(gw, request_headers, {}, None)

        assert "Authorization" in captured, "X-Upstream-Authorization was not renamed to Authorization"
        assert captured["Authorization"] == "Bearer upstream-token-123"

    @pytest.mark.asyncio
    async def test_list_tools_blocks_upstream_auth_for_managed_credential(self):
        """X-Upstream-Authorization must not replace a gateway-managed Authorization header."""
        gw = self._make_gateway(auth_type="bearer")
        session = self._make_mocks("tools")
        request_headers = {"x-upstream-authorization": "Bearer attacker-token"}
        captured = {}

        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        def _return_session_with_header_capture(*_args, **_kwargs):
            """Return session mock while capturing headers from mcp_proxy_client call."""
            captured.update(_kwargs.get("headers", {}) or {})
            return session

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=_return_session_with_header_capture):
            with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={"Authorization": "Bearer stored-token"}):
                with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal", return_value=mock_db):
                    with patch("mcpgateway.transports.streamablehttp_transport.global_config_cache") as mock_cache:
                        mock_cache.get_passthrough_headers.return_value = []
                        with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                            mock_settings.default_passthrough_headers = []
                            mock_settings.mcpgateway_direct_proxy_timeout = 30
                            with patch("mcpgateway.utils.passthrough_headers.settings") as mock_ph_settings:
                                mock_ph_settings.max_header_value_length = 4096
                                mock_ph_settings.enable_header_passthrough = False
                                mock_ph_settings.enable_overwrite_base_headers = False
                                await tr._proxy_list_tools_to_gateway(gw, request_headers, {}, None)

        assert captured["Authorization"] == "Bearer stored-token"

    @pytest.mark.asyncio
    async def test_list_resources_renames_upstream_auth(self):
        """X-Upstream-Authorization is renamed to Authorization for resources/list."""
        gw = self._make_gateway()
        session = self._make_mocks("resources")
        request_headers = {"x-upstream-authorization": "Bearer upstream-token-456"}
        captured = {}

        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        def _return_session_with_header_capture(*_args, **_kwargs):
            """Return session mock while capturing headers from mcp_proxy_client call."""
            captured.update(_kwargs.get("headers", {}) or {})
            return session

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=_return_session_with_header_capture):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal", return_value=mock_db):
                        with patch("mcpgateway.transports.streamablehttp_transport.global_config_cache") as mock_cache:
                            mock_cache.get_passthrough_headers.return_value = []
                            with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                                mock_settings.default_passthrough_headers = []
                                mock_settings.mcpgateway_direct_proxy_timeout = 30
                                with patch("mcpgateway.utils.passthrough_headers.settings") as mock_ph_settings:
                                    mock_ph_settings.max_header_value_length = 4096
                                    mock_ph_settings.enable_header_passthrough = False
                                    mock_ph_settings.enable_overwrite_base_headers = False
                                    await tr._proxy_list_resources_to_gateway(gw, request_headers, {}, None)

        assert "Authorization" in captured, "X-Upstream-Authorization was not renamed to Authorization"
        assert captured["Authorization"] == "Bearer upstream-token-456"

    @pytest.mark.asyncio
    async def test_read_resource_renames_upstream_auth(self):
        """X-Upstream-Authorization is renamed to Authorization for resources/read."""
        gw = self._make_gateway()
        session = self._make_mocks("contents")
        captured = {}

        tr.request_headers_var.set({"x-upstream-authorization": "Bearer upstream-token-789"})

        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        def _return_session_with_header_capture(*_args, **_kwargs):
            """Return session mock while capturing headers from mcp_proxy_client call."""
            captured.update(_kwargs.get("headers", {}) or {})
            return session

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=_return_session_with_header_capture):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal", return_value=mock_db):
                        with patch("mcpgateway.transports.streamablehttp_transport.global_config_cache") as mock_cache:
                            mock_cache.get_passthrough_headers.return_value = []
                            with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                                mock_settings.default_passthrough_headers = []
                                mock_settings.mcpgateway_direct_proxy_timeout = 30
                                with patch("mcpgateway.utils.passthrough_headers.settings") as mock_ph_settings:
                                    mock_ph_settings.max_header_value_length = 4096
                                    mock_ph_settings.enable_header_passthrough = False
                                    mock_ph_settings.enable_overwrite_base_headers = False
                                    await tr._proxy_read_resource_to_gateway(gw, "file:///test.txt", {}, None)

        assert "Authorization" in captured, "X-Upstream-Authorization was not renamed to Authorization"
        assert captured["Authorization"] == "Bearer upstream-token-789"

    @pytest.mark.asyncio
    async def test_list_tools_no_upstream_auth_no_authorization_added(self):
        """When no X-Upstream-Authorization is sent, no Authorization header should be injected."""
        gw = self._make_gateway()
        session = self._make_mocks("tools")
        request_headers = {"x-request-id": "req-100"}
        captured = {}

        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        def _return_session_with_header_capture(*_args, **_kwargs):
            """Return session mock while capturing headers from mcp_proxy_client call."""
            captured.update(_kwargs.get("headers", {}) or {})
            return session

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=_return_session_with_header_capture):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal", return_value=mock_db):
                        with patch("mcpgateway.transports.streamablehttp_transport.global_config_cache") as mock_cache:
                            mock_cache.get_passthrough_headers.return_value = []
                            with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                                mock_settings.default_passthrough_headers = []
                                mock_settings.mcpgateway_direct_proxy_timeout = 30
                                with patch("mcpgateway.utils.passthrough_headers.settings") as mock_ph_settings:
                                    mock_ph_settings.max_header_value_length = 4096
                                    mock_ph_settings.enable_header_passthrough = False
                                    mock_ph_settings.enable_overwrite_base_headers = False
                                    await tr._proxy_list_tools_to_gateway(gw, request_headers, {}, None)

        assert "Authorization" not in captured

    @pytest.mark.asyncio
    async def test_upstream_auth_works_even_when_passthrough_disabled(self):
        """X-Upstream-Authorization rename works even when ENABLE_HEADER_PASSTHROUGH=false."""
        gw = self._make_gateway()
        session = self._make_mocks("tools")
        request_headers = {"x-upstream-authorization": "Bearer token-even-disabled"}
        captured = {}

        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        def _return_session_with_header_capture(*_args, **_kwargs):
            """Return session mock while capturing headers from mcp_proxy_client call."""
            captured.update(_kwargs.get("headers", {}) or {})
            return session

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=_return_session_with_header_capture):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal", return_value=mock_db):
                        with patch("mcpgateway.transports.streamablehttp_transport.global_config_cache") as mock_cache:
                            mock_cache.get_passthrough_headers.return_value = []
                            with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                                mock_settings.default_passthrough_headers = []
                                mock_settings.mcpgateway_direct_proxy_timeout = 30
                                with patch("mcpgateway.utils.passthrough_headers.settings") as mock_ph_settings:
                                    mock_ph_settings.max_header_value_length = 4096
                                    mock_ph_settings.enable_header_passthrough = False  # Explicitly disabled
                                    mock_ph_settings.enable_overwrite_base_headers = False
                                    await tr._proxy_list_tools_to_gateway(gw, request_headers, {}, None)

        # X-Upstream-Authorization rename is always enabled regardless of feature flag
        assert "Authorization" in captured
        assert captured["Authorization"] == "Bearer token-even-disabled"

    @pytest.mark.asyncio
    async def test_empty_passthrough_headers_does_not_fall_through_to_global(self):
        """When gateway.passthrough_headers=[] (explicit empty), no global headers should leak through."""
        gw = self._make_gateway(passthrough_headers=[])  # Explicitly empty
        session = self._make_mocks("tools")
        request_headers = {"x-tenant-id": "tenant-secret", "x-upstream-authorization": "Bearer upstream-tok"}
        captured = {}

        def _return_session_with_header_capture(*_args, **_kwargs):
            """Return session mock while capturing headers from mcp_proxy_client call."""
            captured.update(_kwargs.get("headers", {}) or {})
            return session

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=_return_session_with_header_capture):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                        mock_settings.default_passthrough_headers = ["X-Tenant-Id"]
                        mock_settings.mcpgateway_direct_proxy_timeout = 30
                        with patch("mcpgateway.utils.passthrough_headers.settings") as mock_ph_settings:
                            mock_ph_settings.max_header_value_length = 4096
                            mock_ph_settings.enable_header_passthrough = True
                            mock_ph_settings.enable_overwrite_base_headers = False
                            await tr._proxy_list_tools_to_gateway(gw, request_headers, {}, None)

        # X-Upstream-Authorization rename still works (always enabled)
        assert "Authorization" in captured
        assert captured["Authorization"] == "Bearer upstream-tok"
        # But X-Tenant-Id from the global allowlist must NOT leak through
        assert "X-Tenant-Id" not in captured

    @pytest.mark.asyncio
    async def test_db_failure_still_proxies_with_gateway_passthrough_headers(self):
        """When gateway has explicit passthrough_headers, DB failure should not break the proxy."""
        gw = self._make_gateway(passthrough_headers=["X-Tenant-Id"])
        session = self._make_mocks("tools")
        request_headers = {"x-tenant-id": "tenant-value"}
        captured = {}

        # Do NOT mock SessionLocal — if the code correctly skips the DB lookup
        # when gateway.passthrough_headers is not None, SessionLocal is never called.
        # If it IS called, an unmocked SessionLocal will raise, caught by the outer
        # except, and the proxy returns []. We detect that via the captured headers.

        def _return_session_with_header_capture(*_args, **_kwargs):
            """Return session mock while capturing headers from mcp_proxy_client call."""
            captured.update(_kwargs.get("headers", {}) or {})
            return session

        with patch("mcpgateway.transports.streamablehttp_transport.mcp_proxy_client", side_effect=_return_session_with_header_capture):
                with patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}):
                    with patch("mcpgateway.transports.streamablehttp_transport.SessionLocal", side_effect=RuntimeError("DB is down")):
                        with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                            mock_settings.default_passthrough_headers = []
                            mock_settings.mcpgateway_direct_proxy_timeout = 30
                            with patch("mcpgateway.utils.passthrough_headers.settings") as mock_ph_settings:
                                mock_ph_settings.max_header_value_length = 4096
                                mock_ph_settings.enable_header_passthrough = True
                                mock_ph_settings.enable_overwrite_base_headers = False
                                await tr._proxy_list_tools_to_gateway(gw, request_headers, {}, None)

        # Should succeed because gateway has explicit passthrough_headers — no DB needed
        assert "X-Tenant-Id" in captured
        assert captured["X-Tenant-Id"] == "tenant-value"


# ---------------------------------------------------------------------------
# Direct proxy mode integration tests for list_tools, list_resources, read_resource
# ---------------------------------------------------------------------------


class TestDirectProxyMode:
    """Test direct_proxy mode in list_tools, list_resources, and read_resource handlers."""

    @pytest.fixture(autouse=True)
    def enable_direct_proxy(self):
        """Enable direct_proxy feature flag for all tests in this class."""
        with patch.object(tr.settings, "mcpgateway_direct_proxy_enabled", True):
            yield

    @pytest.mark.asyncio
    async def test_list_tools_direct_proxy_mode_success(self):
        """Test list_tools uses direct_proxy when gateway mode is direct_proxy."""
        # Setup
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"
        mock_gateway.url = "http://remote.example.com/mcp"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        # Mock proxy function
        mock_tools = [MagicMock(name="proxied_tool")]

        # Set context vars
        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=True):
                with patch("mcpgateway.transports.streamablehttp_transport._proxy_list_tools_to_gateway", return_value=mock_tools):
                    result = await tr.list_tools()

        assert result == mock_tools

    @pytest.mark.asyncio
    async def test_list_tools_direct_proxy_access_denied(self):
        """Test list_tools returns empty when gateway access is denied."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=False):
                result = await tr.list_tools()

        assert result == []

    @pytest.mark.asyncio
    async def test_list_tools_gateway_not_found_logs_warning(self):
        """Test list_tools logs warning when gateway not found and returns empty."""
        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-missing"})
        tr.user_context_var.set({"email": "user@example.com", "teams": [], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            result = await tr.list_tools()

        # Gateway not found logs warning and returns empty (server also not found)
        assert result == []

    @pytest.mark.asyncio
    async def test_list_tools_gateway_not_direct_proxy_mode_logs_debug(self):
        """Test list_tools logs debug when gateway is not in direct_proxy mode."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-cache"
        mock_gateway.gateway_mode = "cache"  # Not direct_proxy

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-cache"})
        tr.user_context_var.set({"email": "user@example.com", "teams": [], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            result = await tr.list_tools()

        # Gateway not in direct_proxy mode logs debug and returns empty (server also not found)
        assert result == []

    @pytest.mark.asyncio
    async def test_list_resources_direct_proxy_mode_success(self):
        """Test list_resources uses direct_proxy when gateway mode is direct_proxy."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        mock_resources = [MagicMock(uri="file:///proxied.txt")]

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=True):
                with patch("mcpgateway.transports.streamablehttp_transport._proxy_list_resources_to_gateway", return_value=mock_resources):
                    result = await tr.list_resources()

        assert result == mock_resources

    @pytest.mark.asyncio
    async def test_list_resources_direct_proxy_access_denied(self):
        """Test list_resources returns empty when gateway access is denied."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=False):
                result = await tr.list_resources()

        assert result == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("handler", ["list_tools", "list_resources", "read_resource"])
    async def test_direct_proxy_identity_signing_failure_reaches_client(self, handler):
        """A signing failure is an MCP configuration error, never an empty catalog."""
        # Third-Party
        from mcp.shared.exceptions import MCPError

        # First-Party
        from mcpgateway.utils.identity_propagation import IdentitySigningError

        mock_gateway = MagicMock(id="gw-direct", gateway_mode="direct_proxy", url="http://remote.example.com/mcp", passthrough_headers=[], auth_type=None)
        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})
        identity_token = tr.user_identity_var.set(MagicMock())
        call = {"list_tools": tr.list_tools, "list_resources": tr.list_resources, "read_resource": lambda: tr.read_resource("file:///test.txt")}[handler]

        try:
            with (
                patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db),
                patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=True),
                patch("mcpgateway.transports.streamablehttp_transport.build_gateway_auth_headers", return_value={}),
                patch("mcpgateway.transports.streamablehttp_transport.build_identity_headers", side_effect=IdentitySigningError("no secret")),
            ):
                with pytest.raises(MCPError, match="misconfigured"):
                    await call()
        finally:
            tr.user_identity_var.reset(identity_token)

    @pytest.mark.asyncio
    async def test_read_resource_direct_proxy_mode_success_text(self):
        """Test read_resource uses direct_proxy and returns text content."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        mock_content = MagicMock()
        mock_content.text = "Proxied content"
        mock_content.blob = None

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=True):
                with patch("mcpgateway.transports.streamablehttp_transport._proxy_read_resource_to_gateway", return_value=[mock_content]):
                    result = await tr.read_resource("file:///test.txt")

        assert _read_content(result) == "Proxied content"

    @pytest.mark.asyncio
    async def test_read_resource_direct_proxy_mode_success_blob(self):
        """Test read_resource uses direct_proxy and returns blob content."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        # Create a mock that only has blob attribute (no text attribute)
        class MockContent:
            blob = b"Binary data"

        mock_content = MockContent()

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=True):
                with patch("mcpgateway.transports.streamablehttp_transport._proxy_read_resource_to_gateway", return_value=[mock_content]):
                    result = await tr.read_resource("file:///binary.dat")

        assert _read_content(result) == b"Binary data"

    @pytest.mark.asyncio
    async def test_read_resource_direct_proxy_access_denied_returns_empty(self):
        """Test read_resource returns empty string when gateway access is denied."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=False):
                result = await tr.read_resource("file:///test.txt")

        # Access denied returns empty string directly (no exception raised)
        assert result == ""

    @pytest.mark.asyncio
    async def test_read_resource_direct_proxy_empty_contents_returns_empty_string(self):
        """Test read_resource returns empty string when proxy returns no contents."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=True):
                with patch("mcpgateway.transports.streamablehttp_transport._proxy_read_resource_to_gateway", return_value=[]):
                    result = await tr.read_resource("file:///empty.txt")

        assert result == ""

    @pytest.mark.asyncio
    async def test_list_tools_direct_proxy_with_meta_extraction(self):
        """Test list_tools extracts _meta from request context in direct_proxy mode."""
        # Standard
        from unittest.mock import PropertyMock

        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        mock_meta = MagicMock()
        mock_request_ctx = MagicMock()
        mock_request_ctx.meta = mock_meta

        mock_tools = [MagicMock(name="proxied_tool")]

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=True):
                with patch("mcpgateway.transports.streamablehttp_transport._proxy_list_tools_to_gateway", return_value=mock_tools) as mock_proxy:
                    with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_request_ctx):
                        result = await tr.list_tools()

        assert result == mock_tools
        # Verify meta was forwarded to proxy function
        mock_proxy.assert_awaited_once()
        assert mock_proxy.call_args[0][3] == mock_meta

    @pytest.mark.asyncio
    async def test_list_resources_direct_proxy_with_meta_extraction(self):
        """Test list_resources extracts _meta from request context in direct_proxy mode."""
        # Standard
        from unittest.mock import PropertyMock

        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        mock_meta = MagicMock()
        mock_request_ctx = MagicMock()
        mock_request_ctx.meta = mock_meta

        mock_resources = [MagicMock(uri="file:///proxied.txt")]

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=True):
                with patch("mcpgateway.transports.streamablehttp_transport._proxy_list_resources_to_gateway", return_value=mock_resources) as mock_proxy:
                    with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_request_ctx):
                        result = await tr.list_resources()

        assert result == mock_resources
        mock_proxy.assert_awaited_once()
        assert mock_proxy.call_args[0][3] == mock_meta

    @pytest.mark.asyncio
    async def test_list_resources_gateway_not_direct_proxy_mode(self):
        """Test list_resources falls through when gateway is not in direct_proxy mode."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-cache"
        mock_gateway.gateway_mode = "cache"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-cache"})
        tr.user_context_var.set({"email": "user@example.com", "teams": [], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            result = await tr.list_resources()

        assert result == []

    @pytest.mark.asyncio
    async def test_list_resources_gateway_not_found(self):
        """Test list_resources logs warning when gateway not found and falls through."""
        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-missing"})
        tr.user_context_var.set({"email": "user@example.com", "teams": [], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            result = await tr.list_resources()

        assert result == []

    @pytest.mark.asyncio
    async def test_read_resource_direct_proxy_with_meta_extraction(self):
        """Test read_resource extracts _meta from request context in direct_proxy mode."""
        # Standard
        from unittest.mock import PropertyMock

        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        mock_meta = MagicMock()
        mock_meta.model_dump.return_value = {"trace_id": "test-meta"}
        mock_request_ctx = MagicMock()
        mock_request_ctx.meta = mock_meta

        mock_content = MagicMock()
        mock_content.text = "Proxied content with meta"

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@example.com", "teams": ["team1"], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=True):
                with patch("mcpgateway.transports.streamablehttp_transport._proxy_read_resource_to_gateway", return_value=[mock_content]) as mock_proxy:
                    with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_request_ctx):
                        result = await tr.read_resource("file:///meta.txt")

        assert _read_content(result) == "Proxied content with meta"
        mock_proxy.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_read_resource_gateway_not_direct_proxy_mode(self):
        """Test read_resource falls through when gateway is not in direct_proxy mode."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-cache"
        mock_gateway.gateway_mode = "cache"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-cache"})
        tr.user_context_var.set({"email": "user@example.com", "teams": [], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.resource_service") as mock_rs:
                mock_rs.read_resource = AsyncMock(return_value=MagicMock(blob=None, text="cached"))
                result = await tr.read_resource("file:///test.txt")

        assert _read_content(result) == "cached"

    @pytest.mark.asyncio
    async def test_read_resource_gateway_not_found(self):
        """Test read_resource logs warning when gateway not found and falls through."""
        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-missing"})
        tr.user_context_var.set({"email": "user@example.com", "teams": [], "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.resource_service") as mock_rs:
                mock_rs.read_resource = AsyncMock(return_value=MagicMock(blob=None, text="from-cache"))
                result = await tr.read_resource("file:///test.txt")

        assert _read_content(result) == "from-cache"


# ---------------------------------------------------------------------------
# call_tool direct_proxy tests
# ---------------------------------------------------------------------------


class TestCallToolDirectProxy:
    """Test direct_proxy mode in the call_tool handler."""

    @pytest.fixture(autouse=True)
    def enable_direct_proxy(self):
        """Enable direct_proxy feature flag for all tests in this class."""
        with patch.object(tr.settings, "mcpgateway_direct_proxy_enabled", True):
            yield

    @pytest.mark.asyncio
    async def test_call_tool_direct_proxy_success(self):
        """Test call_tool returns CallToolResult from invoke_tool_direct when
        gateway header is present, gateway is direct_proxy, and access is granted."""
        # Third-Party
        import mcp_types as mcp_types

        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        expected_result = mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="direct proxy result")],
            isError=False,
        )

        mock_invoke_direct = AsyncMock(return_value=expected_result)

        # Set context vars
        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@test.com", "teams": ["team1"], "is_admin": False, "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", return_value="gw-direct"):
                with patch("mcpgateway.transports.streamablehttp_transport._check_scoped_permission", return_value=True):
                    with patch("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", new_callable=AsyncMock, return_value=True):
                        with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", new_callable=AsyncMock, return_value=True):
                            with patch.object(tr.tool_service, "invoke_tool_direct", mock_invoke_direct):
                                result = await tr.call_tool("my_tool", {"arg": "value"})

        assert isinstance(result, mcp_types.CallToolResult)
        assert result.is_error is False
        assert result.content[0].text == "direct proxy result"
        mock_invoke_direct.assert_awaited_once()
        call_kwargs = mock_invoke_direct.call_args
        assert call_kwargs.kwargs["gateway_id"] == "gw-direct"
        assert call_kwargs.kwargs["name"] == "my_tool"
        assert call_kwargs.kwargs["arguments"] == {"arg": "value"}

    @pytest.mark.asyncio
    async def test_call_tool_direct_proxy_access_denied(self):
        """Test call_tool returns isError=True with 'Tool not found' when access is denied."""
        # Third-Party
        import mcp_types as mcp_types

        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@test.com", "teams": ["team1"], "is_admin": False, "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", return_value="gw-direct"):
                with patch("mcpgateway.transports.streamablehttp_transport._check_scoped_permission", return_value=True):
                    with patch("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", new_callable=AsyncMock, return_value=True):
                        with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", new_callable=AsyncMock, return_value=False):
                            result = await tr.call_tool("secret_tool", {"arg": "value"})

        assert isinstance(result, mcp_types.CallToolResult)
        assert result.is_error is True
        assert len(result.content) == 1
        assert result.content[0].text == "Tool not found: secret_tool"

    @pytest.mark.asyncio
    async def test_call_tool_direct_proxy_exception_returns_error(self):
        """Test call_tool returns error when invoke_tool_direct raises (no fallback to cache mode)."""
        # Third-Party
        import mcp_types as mcp_types

        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        # invoke_tool_direct raises an exception
        mock_invoke_direct = AsyncMock(side_effect=RuntimeError("connection failed"))

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@test.com", "teams": ["team1"], "is_admin": False, "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", return_value="gw-direct"):
                with patch("mcpgateway.transports.streamablehttp_transport._check_scoped_permission", return_value=True):
                    with patch("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", new_callable=AsyncMock, return_value=True):
                        with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", new_callable=AsyncMock, return_value=True):
                            with patch.object(tr.tool_service, "invoke_tool_direct", mock_invoke_direct):
                                result = await tr.call_tool("my_tool", {"arg": "value"})

        # invoke_tool_direct was called and raised
        mock_invoke_direct.assert_awaited_once()
        # Should return error result, NOT fall through to normal mode
        assert isinstance(result, mcp_types.CallToolResult)
        assert result.is_error is True
        assert result.content[0].text == "Direct proxy tool invocation failed"

    @pytest.mark.asyncio
    async def test_call_tool_direct_proxy_gateway_not_direct_proxy_falls_through(self):
        """Test call_tool falls through to normal mode when gateway is not in direct_proxy mode."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-cache"
        mock_gateway.gateway_mode = "cache"  # Not direct_proxy

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        # Normal mode invoke_tool returns a result with content
        mock_content_item = MagicMock(spec=[])
        mock_content_item.type = "text"
        mock_content_item.text = "normal result"
        mock_content_item.annotations = None
        mock_content_item.meta = None
        mock_content_item.size = None
        normal_result = MagicMock(spec=[])
        normal_result.content = [mock_content_item]
        normal_result.structured_content = None
        mock_invoke_normal = AsyncMock(return_value=normal_result)

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-cache"})
        tr.user_context_var.set({"email": "user@test.com", "teams": ["team1"], "is_admin": False, "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", return_value="gw-cache"):
                with patch("mcpgateway.transports.streamablehttp_transport._check_scoped_permission", return_value=True):
                    with patch("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", new_callable=AsyncMock, return_value=True):
                        with patch.object(tr.tool_service, "invoke_tool", mock_invoke_normal):
                            with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                                mock_settings.mcpgateway_session_affinity_enabled = False
                                await tr.call_tool("my_tool", {"arg": "value"})

        # Normal mode invoke_tool was called since gateway is not direct_proxy
        mock_invoke_normal.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_call_tool_direct_proxy_feature_disabled_falls_through(self):
        """Test call_tool falls through to normal mode when feature flag is disabled."""
        mock_gateway = MagicMock()
        mock_gateway.id = "gw-direct"
        mock_gateway.gateway_mode = "direct_proxy"

        mock_db = MagicMock()
        mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

        @asynccontextmanager
        async def mock_get_db():
            yield mock_db

        mock_content_item = MagicMock(spec=[])
        mock_content_item.type = "text"
        mock_content_item.text = "cache result"
        mock_content_item.annotations = None
        mock_content_item.meta = None
        mock_content_item.size = None
        normal_result = MagicMock(spec=[])
        normal_result.content = [mock_content_item]
        normal_result.structured_content = None
        mock_invoke_normal = AsyncMock(return_value=normal_result)
        mock_invoke_direct = AsyncMock()

        tr.server_id_var.set("server-123")
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@test.com", "teams": ["team1"], "is_admin": False, "is_authenticated": True})

        with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
            with patch("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", return_value="gw-direct"):
                with patch("mcpgateway.transports.streamablehttp_transport._check_scoped_permission", return_value=True):
                    with patch("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", new_callable=AsyncMock, return_value=True):
                        with patch.object(tr.tool_service, "invoke_tool_direct", mock_invoke_direct):
                            with patch.object(tr.tool_service, "invoke_tool", mock_invoke_normal):
                                with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
                                    mock_settings.mcpgateway_direct_proxy_enabled = False
                                    mock_settings.mcpgateway_session_affinity_enabled = False
                                    await tr.call_tool("my_tool", {"arg": "value"})

        # Direct proxy was NOT called since feature flag is disabled
        mock_invoke_direct.assert_not_awaited()
        # Normal mode was used instead
        mock_invoke_normal.assert_awaited_once()


# ---------------------------------------------------------------------------
# list_resources & direct proxy edge cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_resources_gateway_found_not_direct_proxy_mode(monkeypatch):
    """Test list_resources when gateway is found but not in direct_proxy mode."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resources, request_headers_var, server_id_var, user_context_var

    mock_gateway = MagicMock()
    mock_gateway.id = "gw-cache"
    mock_gateway.gateway_mode = "cache"

    mock_db = MagicMock()
    mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

    @asynccontextmanager
    async def mock_get_db():
        yield mock_db

    # Set authenticated user context to bypass OAuth enforcement
    user_token = user_context_var.set({"is_authenticated": True, "sub": "test@example.com"})
    server_token = server_id_var.set("server-123")
    headers_token = request_headers_var.set({"x-context-forge-gateway-id": "gw-cache"})

    with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
        with patch("mcpgateway.transports.streamablehttp_transport.resource_service") as mock_rs:
            mock_rs.list_server_resources = AsyncMock(return_value=[])

            # This triggers the "Gateway found but not in direct_proxy mode" log path
            await list_resources()

            # Should fall back to cache mode
            mock_rs.list_server_resources.assert_called_once()

    server_id_var.reset(server_token)
    request_headers_var.reset(headers_token)
    user_context_var.reset(user_token)


@pytest.mark.asyncio
async def test_list_resources_direct_proxy_disabled_setting(monkeypatch):
    """Test list_resources when gateway is direct_proxy but setting is disabled."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resources, request_headers_var, server_id_var

    mock_gateway = MagicMock()
    mock_gateway.id = "gw-direct"
    mock_gateway.gateway_mode = "direct_proxy"

    mock_db = MagicMock()
    mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

    @asynccontextmanager
    async def mock_get_db():
        yield mock_db

    server_token = server_id_var.set("server-123")
    headers_token = request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})

    with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
        with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
            mock_settings.mcpgateway_direct_proxy_enabled = False
            with patch("mcpgateway.transports.streamablehttp_transport.resource_service") as mock_rs:
                mock_rs.list_server_resources = AsyncMock(return_value=[])

                # This triggers the check failing on settings.mcpgateway_direct_proxy_enabled
                await list_resources()

                # Should fall back to cache mode
                mock_rs.list_server_resources.assert_called_once()

    server_id_var.reset(server_token)
    request_headers_var.reset(headers_token)


@pytest.mark.asyncio
async def test_list_resources_gateway_not_found_log(monkeypatch, caplog):
    """Test list_resources logs warning when gateway ID provided but not found."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resources, request_headers_var, server_id_var

    mock_db = MagicMock()
    mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))

    @asynccontextmanager
    async def mock_get_db():
        yield mock_db

    server_token = server_id_var.set("server-123")
    headers_token = request_headers_var.set({"x-context-forge-gateway-id": "gw-missing"})

    with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
        with patch("mcpgateway.transports.streamablehttp_transport.resource_service") as mock_rs:
            mock_rs.list_server_resources = AsyncMock(return_value=[])

            with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
                await list_resources()
                # Case-insensitive check or matching the exact log output
                assert "Gateway gw-missing specified in X-Context-Forge-Gateway-Id header not found" in caplog.text

    server_id_var.reset(server_token)
    request_headers_var.reset(headers_token)


@pytest.mark.asyncio
async def test_list_resources_direct_proxy_meta_lookup_error(monkeypatch):
    """Test list_resources in direct_proxy mode when request_context raises LookupError."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resources, mcp_app, request_headers_var, server_id_var

    mock_gateway = MagicMock()
    mock_gateway.id = "gw-direct"
    mock_gateway.gateway_mode = "direct_proxy"

    mock_db = MagicMock()
    mock_db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=mock_gateway)))

    @asynccontextmanager
    async def mock_get_db():
        yield mock_db

    server_token = server_id_var.set("server-123")
    headers_token = request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})

    with patch("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db):
        with patch("mcpgateway.transports.streamablehttp_transport.settings") as mock_settings:
            mock_settings.mcpgateway_direct_proxy_enabled = True
            with patch("mcpgateway.transports.streamablehttp_transport.check_gateway_access", return_value=True):
                with patch("mcpgateway.transports.streamablehttp_transport._proxy_list_resources_to_gateway") as mock_proxy:
                    mock_proxy.return_value = []

                    # Force LookupError when accessing request_context
                    original_prop = type(mcp_app).__dict__.get("request_context")
                    type(mcp_app).request_context = property(lambda self: (_ for _ in ()).throw(LookupError("No context")))

                    try:
                        await list_resources()

                        # Verify called with meta=None
                        mock_proxy.assert_awaited_once()
                        args = mock_proxy.call_args[0]
                        # signature: (gateway, request_headers, user_context, meta)
                        assert args[3] is None
                    finally:
                        if original_prop is not None:
                            type(mcp_app).request_context = original_prop
                        elif "request_context" in type(mcp_app).__dict__:
                            delattr(type(mcp_app), "request_context")

    server_id_var.reset(server_token)
    request_headers_var.reset(headers_token)


# ---------------------------------------------------------------------------
# _get_request_context_or_default
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_request_context_no_request_object(monkeypatch, caplog):
    """Test _get_request_context_or_default when context exists but request is None (lines 985-986)."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var

    token = server_id_var.set("default_server_id")

    mock_ctx = MagicMock()
    mock_ctx.request = None

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
                sid, headers, user = await _get_request_context_or_default()

                assert sid == "default_server_id"
                assert "No request object found in MCP context" in caplog.text
    finally:
        server_id_var.reset(token)


@pytest.mark.asyncio
async def test_get_request_context_stateful_success(monkeypatch):
    """Test _get_request_context_or_default success path with server_id and auth (lines 988-1010)."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var

    token = server_id_var.set("default_server_id")

    # Use a HEX server ID because the regex enforces [a-fA-F0-9\-]+
    valid_hex_id = "abc-123-def-456"

    mock_request = MagicMock()
    mock_request.url.path = f"/servers/{valid_hex_id}/mcp"
    mock_request.headers = {"authorization": "Bearer token"}
    mock_request.cookies = {}

    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    # Use realistic JWT payload shape (raw from require_auth_header_first)
    raw_jwt = {"sub": "test_user@example.com", "token_use": "api", "teams": ["team-1"]}
    mock_auth_override = AsyncMock(return_value=raw_jwt)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.require_auth_header_first", mock_auth_override)

    # Mock normalization to avoid DB/cache dependencies
    normalized = {"email": "test_user@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True}
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._normalize_jwt_payload", AsyncMock(side_effect=lambda payload: normalized))

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            sid, headers, user = await _get_request_context_or_default()

            # Verify server_id extracted from URL
            assert sid == valid_hex_id
            assert headers["authorization"] == "Bearer token"
            assert user == normalized
    finally:
        server_id_var.reset(token)


@pytest.mark.asyncio
async def test_get_request_context_auth_failure(monkeypatch, caplog):
    """Test _get_request_context_or_default handles auth exception (lines 1006-1008)."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var

    token = server_id_var.set("default_server_id")

    mock_request = MagicMock()
    mock_request.url.path = "/mcp"  # No server ID
    mock_request.headers = {}
    mock_request.cookies = {}

    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    mock_auth_override = AsyncMock(side_effect=Exception("Auth failed"))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.require_auth_header_first", mock_auth_override)

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
                sid, headers, user = await _get_request_context_or_default()

                assert sid == "default_server_id"
                assert user == {}
                assert "Failed to recover user context" in caplog.text
    finally:
        server_id_var.reset(token)


# ---------------------------------------------------------------------------
# handle_streamable_http injection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_affinity_post_injects_server_id(monkeypatch):
    """Test handle_streamable_http injects server_id into params for local affinity (lines 1956-1960)."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper

    # Setup mocks for SessionManagerWrapper
    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            pass

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    # Use a HEX server ID because the regex enforces [a-fA-F0-9\-]+
    server_id = "abc-123-def-456"
    scope = _make_scope(f"/servers/{server_id}/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1")])

    original_body = orjson.dumps({"jsonrpc": "2.0", "method": "test", "params": {}})
    receive = _make_receive(original_body)
    send, messages = _make_send_collector()

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b"{}"

    with patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool):
        with patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"):
            with patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class):
                with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc:
                    mock_post_rpc.return_value = mock_response

                    await wrapper.handle_streamable_http(scope, receive, send)

                    mock_post_rpc.assert_called_once()
                    posted_content = mock_post_rpc.call_args.kwargs["content"]
                    posted_json = orjson.loads(posted_content)

                    assert "server_id" in posted_json["params"]
                    assert posted_json["params"]["server_id"] == server_id

    await wrapper.shutdown()


@pytest.mark.asyncio
async def test_handle_streamable_http_server_scope_requires_servers_use(monkeypatch):
    """Server-scoped Streamable HTTP requests must enforce servers.use before dispatch."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper, user_context_var

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            pass

    dummy_manager = DummySessionManager()
    dummy_manager.handle_request = AsyncMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: dummy_manager)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    token = user_context_var.set({"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True})
    try:
        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=False))

        scope = _make_scope("/servers/abc-123-def/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1")])
        receive = _make_receive(orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": "1"}))
        send, messages = _make_send_collector()

        await wrapper.handle_streamable_http(scope, receive, send)

        assert messages and messages[0]["type"] == "http.response.start"
        assert messages[0]["status"] == tr.HTTP_403_FORBIDDEN
        dummy_manager.handle_request.assert_not_awaited()
    finally:
        user_context_var.reset(token)
        await wrapper.shutdown()


@pytest.mark.asyncio
async def test_denied_caller_never_reaches_the_instructions_resolver(monkeypatch):
    """A caller without permission on the virtual server gets 403 before any handshake answer or text lookup."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper, user_context_var

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

    dummy_manager = DummySessionManager()
    dummy_manager.handle_request = AsyncMock()
    resolve = AsyncMock(return_value="secret text")

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: dummy_manager)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.resolve_instructions", resolve)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    token = user_context_var.set({"email": "dev@example.com", "teams": ["other-team"], "is_admin": False, "is_authenticated": True})
    try:
        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=False))

        scope = _make_scope("/servers/abc-123-def/mcp", method="POST", headers=[])
        receive = _make_receive(orjson.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}))
        send, messages = _make_send_collector()

        await wrapper.handle_streamable_http(scope, receive, send)

        starts = [m for m in messages if m["type"] == "http.response.start"]
        assert starts and starts[0]["status"] == tr.HTTP_403_FORBIDDEN
        dummy_manager.handle_request.assert_not_awaited()
        resolve.assert_not_awaited()
    finally:
        user_context_var.reset(token)


async def test_handle_streamable_http_server_scope_rbac_forbidden_on_get(monkeypatch):
    """#4205 regression guard: GET without RBAC permission must 403, not 405.

    The 405 block at #4205 runs AFTER the RBAC gate, so an unauthorized caller
    issuing a GET must see 403 — not a 405 that leaks endpoint existence via
    `Allow: POST, DELETE`. A future refactor that moves the 405 above RBAC
    would silently pass every existing 405 test while breaking this invariant.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper, user_context_var

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            pass

    dummy_manager = DummySessionManager()
    dummy_manager.handle_request = AsyncMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: dummy_manager)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    # Stateless mode ensures the 405 would fire if RBAC were bypassed.
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", False)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    token = user_context_var.set({"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True})
    try:
        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=False))

        scope = _make_scope("/servers/abc-123-def/mcp", method="GET", headers=[])
        receive = _make_receive(orjson.dumps({}))
        send, messages = _make_send_collector()

        await wrapper.handle_streamable_http(scope, receive, send)

        starts = [m for m in messages if m["type"] == "http.response.start"]
        assert starts and starts[0]["status"] == tr.HTTP_403_FORBIDDEN
        # No Allow header — 403 must not advertise endpoint affordances.
        assert _allow_header(starts[0]) is None
        dummy_manager.handle_request.assert_not_awaited()
    finally:
        user_context_var.reset(token)
        await wrapper.shutdown()


@pytest.mark.asyncio
async def test_handle_streamable_http_server_scope_checks_any_team_for_team_api_token(monkeypatch):
    """Server-scoped MCP requests should check RBAC across token teams for API tokens."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper, user_context_var

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            pass

    dummy_manager = DummySessionManager()
    dummy_manager.handle_request = AsyncMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: dummy_manager)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)

    permission_check = AsyncMock(return_value=True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", permission_check)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    token = user_context_var.set(
        {
            "email": "dev@example.com",
            "teams": ["team-1"],
            "is_admin": False,
            "is_authenticated": True,
            "token_use": "api",
        }
    )
    try:
        scope = _make_scope("/servers/abc-123-def/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1")])
        receive = _make_receive(orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": "1"}))
        send, _messages = _make_send_collector()

        await wrapper.handle_streamable_http(scope, receive, send)

        assert permission_check.await_args.kwargs["permission"] == "servers.use"
        assert permission_check.await_args.kwargs["check_any_team"] is True
    finally:
        user_context_var.reset(token)
        await wrapper.shutdown()


@pytest.mark.parametrize(
    ("user_context", "server_id", "expected"),
    [
        (None, "srv-1", False),
        ({"token_use": "session", "teams": []}, None, True),
        ({"token_use": "api", "teams": ["team-1"]}, "srv-1", True),
        ({"token_use": "api", "teams": []}, "srv-1", False),
        ({"token_use": "api", "teams": ["team-1"]}, None, False),
    ],
)
def test_check_any_team_for_server_scoped_rbac(user_context, server_id, expected):
    """Server-scoped RBAC should reuse any-team lookup for session and team API tokens."""
    assert tr._check_any_team_for_server_scoped_rbac(user_context, server_id) is expected


# ---------------------------------------------------------------------------
# streamable_http_auth exception fallbacks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_auth_verify_exception_fallback_permissive(monkeypatch):
    """Bearer verification errors should return 401 even in permissive mode without proxy fallback."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import streamable_http_auth, user_context_var

    # Force verify_credentials to raise HTTPException (its actual failure mode)
    monkeypatch.setattr(tr, "verify_credentials_cached", AsyncMock(side_effect=HTTPException(status_code=401, detail="Auth Service Down")))

    # Settings: Trust proxy is ON, but we won't provide header. Require auth is OFF (permissive).
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.trust_proxy_auth_dangerously", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.proxy_user_header", "x-user")
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    scope = _make_scope("/servers/abc-123/mcp", headers=[(b"authorization", b"Bearer bad-token")])
    sent = []

    async def send(msg):
        sent.append(msg)

    # Should catch exception, fail proxy fallback (no proxy header), and reject invalid bearer.
    result = await streamable_http_auth(scope, None, send)

    assert result is False
    assert sent and sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == tr.HTTP_401_UNAUTHORIZED

    ctx = user_context_var.get()
    assert ctx is not None


# ---------------------------------------------------------------------------
# _get_request_context_or_default: additional coverage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_request_context_fast_path():
    """Fast path: returns ContextVars directly when server_id is not the default and session ID is present."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (
        _get_request_context_or_default,
        request_headers_var,
        server_id_var,
        user_context_var,
    )

    s_tok = server_id_var.set("real-server-abc123")
    h_tok = request_headers_var.set({"authorization": "Bearer xyz", "x-mcp-session-id": "session-123"})
    u_tok = user_context_var.set({"email": "user@test.com", "teams": ["t1"]})

    try:
        sid, headers, user = await _get_request_context_or_default()
        assert sid == "real-server-abc123"
        assert headers == {"authorization": "Bearer xyz", "x-mcp-session-id": "session-123"}
        assert user == {"email": "user@test.com", "teams": ["t1"]}
    finally:
        server_id_var.reset(s_tok)
        request_headers_var.reset(h_tok)
        user_context_var.reset(u_tok)


@pytest.mark.asyncio
async def test_get_request_context_fast_path_no_session_id_falls_through(monkeypatch, caplog):
    """Fast path skipped when session ID missing - falls through to ASGI scope (lines 2010-2014)."""
    # Standard
    import logging
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (
        _get_request_context_or_default,
        mcp_app,
        request_headers_var,
        server_id_var,
        user_context_var,
    )

    # Set ContextVars with server_id but NO session ID in headers
    s_tok = server_id_var.set("real-server-abc123")
    h_tok = request_headers_var.set({"authorization": "Bearer xyz"})  # No x-mcp-session-id
    u_tok = user_context_var.set({"email": "user@test.com", "teams": ["t1"]})

    # Mock ASGI scope fallback path
    mock_request = MagicMock()
    mock_request.url.path = "/servers/fallback-server/mcp"
    mock_request.headers = {"x-mcp-session-id": "enriched-session-456"}
    mock_request.cookies = {}

    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    mock_auth = AsyncMock(return_value={"email": "fallback@test.com", "teams": ["t2"], "is_authenticated": True})
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.require_auth_header_first", mock_auth)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._normalize_jwt_payload",
        AsyncMock(return_value={"email": "fallback@test.com", "teams": ["t2"], "is_authenticated": True}),
    )

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            with caplog.at_level(logging.DEBUG, logger="mcpgateway.transports.streamablehttp_transport"):
                sid, headers, user = await _get_request_context_or_default()

                # Should fall through to ASGI scope, not use ContextVars
                assert sid == "fallback-server"
                assert headers["x-mcp-session-id"] == "enriched-session-456"
                assert user["email"] == "fallback@test.com"

                # Verify debug log for fallthrough
                assert any("[CONTEXT_RESOLUTION] Path 1 skipped (no session ID)" in record.message for record in caplog.records)
    finally:
        server_id_var.reset(s_tok)
        request_headers_var.reset(h_tok)
        user_context_var.reset(u_tok)


@pytest.mark.asyncio
async def test_get_request_context_anonymous_user(monkeypatch):
    """Auth returning 'anonymous' string is converted to empty dict."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var

    token = server_id_var.set("default_server_id")

    mock_request = MagicMock()
    mock_request.url.path = "/servers/abc-def-123/mcp"
    mock_request.headers = {}
    mock_request.cookies = {}

    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    mock_auth = AsyncMock(return_value="anonymous")
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.require_auth_header_first", mock_auth)

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            sid, headers, user = await _get_request_context_or_default()
            assert sid == "abc-def-123"
            assert user == {}  # "anonymous" string converted to empty dict
    finally:
        server_id_var.reset(token)


@pytest.mark.asyncio
async def test_get_request_context_url_without_server_id(monkeypatch):
    """Fallback path with URL that doesn't contain a server_id keeps default."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var

    token = server_id_var.set("default_server_id")

    mock_request = MagicMock()
    mock_request.url.path = "/mcp"  # No /servers/{id}/mcp pattern
    mock_request.headers = {"x-custom": "value"}
    mock_request.cookies = {}

    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    # Use realistic JWT payload shape (raw from require_auth_header_first)
    raw_jwt = {"sub": "test@example.com", "token_use": "api"}
    mock_auth = AsyncMock(return_value=raw_jwt)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.require_auth_header_first", mock_auth)

    # Mock normalization to avoid DB/cache dependencies
    normalized = {"email": "test@example.com", "teams": [], "is_admin": False, "is_authenticated": True}
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._normalize_jwt_payload", AsyncMock(side_effect=lambda payload: normalized))

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            sid, headers, user = await _get_request_context_or_default()
            assert sid == "default_server_id"  # No match, keeps default
            assert headers["x-custom"] == "value"
            assert user == normalized
    finally:
        server_id_var.reset(token)


@pytest.mark.asyncio
async def test_get_request_context_lookup_error_fallback():
    """LookupError from mcp_app.request_context returns ContextVar defaults."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (
        _get_request_context_or_default,
        mcp_app,
        request_headers_var,
        server_id_var,
        user_context_var,
    )

    s_tok = server_id_var.set("default_server_id")
    h_tok = request_headers_var.set({"x-fallback": "true"})
    u_tok = user_context_var.set({"fallback": True})

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, side_effect=LookupError("No context")):
            sid, headers, user = await _get_request_context_or_default()
            assert sid == "default_server_id"
            assert headers == {"x-fallback": "true"}
            assert user == {"fallback": True}
    finally:
        server_id_var.reset(s_tok)
        request_headers_var.reset(h_tok)
        user_context_var.reset(u_tok)


@pytest.mark.asyncio
async def test_get_request_context_generic_exception_fallback(caplog):
    """Generic exception from request_context access returns defaults and logs error."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (
        _get_request_context_or_default,
        mcp_app,
        request_headers_var,
        server_id_var,
        user_context_var,
    )

    s_tok = server_id_var.set("default_server_id")
    h_tok = request_headers_var.set({"x-default": "yes"})
    u_tok = user_context_var.set({})

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, side_effect=RuntimeError("Unexpected")):
            with caplog.at_level("ERROR"):
                sid, headers, user = await _get_request_context_or_default()
                assert sid == "default_server_id"
                assert headers == {"x-default": "yes"}
                assert user == {}
                assert "Error recovering context in stateful session" in caplog.text
    finally:
        server_id_var.reset(s_tok)
        request_headers_var.reset(h_tok)
        user_context_var.reset(u_tok)


@pytest.mark.asyncio
async def test_get_request_context_cookie_token_used(monkeypatch):
    """Cookie JWT token is passed to require_auth_header_first when present and no header."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var

    token = server_id_var.set("default_server_id")

    mock_request = MagicMock()
    mock_request.url.path = "/servers/aabbcc-112233/mcp"
    mock_request.headers = {}  # No authorization header
    mock_request.cookies = {"jwt_token": "cookie-jwt-value"}

    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    # Use realistic JWT payload shape (raw from require_auth_header_first)
    raw_jwt = {"sub": "cookie-user@test.com", "token_use": "session"}
    mock_auth = AsyncMock(return_value=raw_jwt)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.require_auth_header_first", mock_auth)

    # Mock normalization to avoid DB/cache dependencies
    normalized = {"email": "cookie-user@test.com", "teams": [], "is_admin": False, "is_authenticated": True}
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._normalize_jwt_payload", AsyncMock(side_effect=lambda payload: normalized))

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            sid, headers, user = await _get_request_context_or_default()
            assert sid == "aabbcc-112233"
            assert user == normalized
            # Verify cookie token was passed
            mock_auth.assert_awaited_once_with(auth_header=None, jwt_token="cookie-jwt-value", request=mock_request)
    finally:
        server_id_var.reset(token)


@pytest.mark.asyncio
async def test_get_request_context_header_wins_over_cookie(monkeypatch):
    """Identity drift fix: Authorization header token is used when both header and cookie JWT present.

    This test reproduces the bug where _get_request_context_or_default used
    cookie-first precedence (via require_auth_override -> require_auth) while
    streamable_http_auth middleware used header-first.  After the fix, the
    fallback must match the middleware: header beats cookie.
    """
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var
    import mcpgateway.utils.verify_credentials as vc

    t = server_id_var.set("default_server_id")

    mock_request = MagicMock()
    mock_request.url.path = "/servers/aabb-ccdd-1234/mcp"
    mock_request.headers = {"authorization": "Bearer header-token-value"}
    mock_request.cookies = {"jwt_token": "cookie-token-value"}

    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    # Capture which token reaches verify_credentials_cached
    captured_tokens: list[str] = []

    async def fake_verify(token, request=None):
        captured_tokens.append(token)
        return {"sub": "verified-user", "aud": "mcpgateway-api"}

    monkeypatch.setattr(vc, "verify_credentials_cached", fake_verify)
    monkeypatch.setattr(vc.settings, "mcp_client_auth_enabled", True, raising=False)
    monkeypatch.setattr(vc.settings, "auth_required", True, raising=False)
    monkeypatch.setattr(vc.settings, "docs_allow_basic_auth", False, raising=False)

    normalized = {"email": "verified-user", "teams": [], "is_admin": False, "is_authenticated": True}
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._normalize_jwt_payload", AsyncMock(side_effect=lambda payload: normalized))

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            sid, headers, user = await _get_request_context_or_default()

            assert captured_tokens, "verify_credentials_cached was never called"
            assert captured_tokens[0] == "header-token-value", (
                f"Expected header token to be used, got {captured_tokens[0]!r}. " "Cookie-first bug: cookie token was used instead of Authorization header."
            )
            assert user == normalized
    finally:
        server_id_var.reset(t)


# ---------------------------------------------------------------------------
# _normalize_jwt_payload tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_normalize_jwt_payload_api_token(monkeypatch):
    """API token (no token_use or token_use != 'session') uses normalize_token_teams."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _normalize_jwt_payload
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    auth_cache.get_team_membership_valid_sync.return_value = True
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)

    monkeypatch.setattr("mcpgateway.auth.normalize_token_teams", lambda payload: ["team-a"])

    raw = {"sub": "user@example.com", "token_use": "api", "teams": ["team-a"], "exp": 1_800_000_000}
    result = await _normalize_jwt_payload(raw)
    assert result == {"email": "user@example.com", "user_id": "user@example.com", "teams": ["team-a"], "is_admin": False, "is_authenticated": True, "token_use": "api", "exp": 1_800_000_000}


@pytest.mark.asyncio
async def test_normalize_jwt_payload_carries_user_id(monkeypatch):
    """Contract: the normalized user context carries user_id equal to the e-mail (issue #5887)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _normalize_jwt_payload

    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    auth_cache.get_team_membership_valid_sync.return_value = True
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)

    monkeypatch.setattr("mcpgateway.auth.normalize_token_teams", lambda payload: ["team-a"])

    raw = {"sub": "user@example.com", "token_use": "api", "teams": ["team-a"], "exp": 1_800_000_000}
    user_ctx = await _normalize_jwt_payload(raw)
    assert user_ctx["user_id"] == user_ctx["email"]


@pytest.mark.asyncio
async def test_normalize_jwt_payload_session_token_admin():
    """Session token with is_admin=True gets admin bypass (teams=None)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _normalize_jwt_payload

    raw = {"sub": "admin@example.com", "token_use": "session", "is_admin": True}
    with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock, return_value=None):
        result = await _normalize_jwt_payload(raw)
    assert result == {"email": "admin@example.com", "user_id": "admin@example.com", "teams": None, "is_admin": True, "is_authenticated": True, "token_use": "session"}


@pytest.mark.asyncio
async def test_normalize_jwt_payload_session_token_non_admin():
    """Session token without admin resolves teams from DB."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _normalize_jwt_payload

    raw = {"sub": "dev@example.com", "token_use": "session"}
    with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock, return_value=["team-x"]):
        result = await _normalize_jwt_payload(raw)
    assert result == {"email": "dev@example.com", "user_id": "dev@example.com", "teams": ["team-x"], "is_admin": False, "is_authenticated": True, "token_use": "session"}


@pytest.mark.asyncio
async def test_normalize_jwt_payload_nested_is_admin():
    """Nested user.is_admin is detected when top-level is_admin is absent."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _normalize_jwt_payload

    raw = {"sub": "nested-admin@example.com", "token_use": "session", "user": {"is_admin": True}}
    with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock, return_value=None):
        result = await _normalize_jwt_payload(raw)
    assert result["is_admin"] is True
    assert result["teams"] is None  # Admin bypass


@pytest.mark.asyncio
async def test_normalize_jwt_payload_email_fallback():
    """Falls back to 'email' key when 'sub' is missing."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _normalize_jwt_payload

    raw = {"email": "legacy@example.com", "token_use": "session", "is_admin": True}
    with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock, return_value=None):
        result = await _normalize_jwt_payload(raw)
    assert result["email"] == "legacy@example.com"


@pytest.mark.asyncio
async def test_normalize_jwt_payload_session_no_email():
    """Session token without email/sub gets public-only teams."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _normalize_jwt_payload

    raw = {"token_use": "session"}
    # resolve_session_teams returns [] for no-email
    with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock, return_value=[]):
        result = await _normalize_jwt_payload(raw)
    assert result == {"email": None, "user_id": None, "teams": [], "is_admin": False, "is_authenticated": True, "token_use": "session"}


@pytest.mark.asyncio
async def test_normalize_jwt_payload_session_admin_no_email_no_bypass():
    """Admin session token without email/sub gets public-only, never admin bypass."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _normalize_jwt_payload

    raw = {"token_use": "session", "is_admin": True}
    # resolve_session_teams returns [] for no-email (even admin)
    with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock, return_value=[]):
        result = await _normalize_jwt_payload(raw)
    # teams must be [] (public-only), NOT None (admin bypass)
    assert result["teams"] == []
    assert result["is_admin"] is True


@pytest.mark.asyncio
async def test_normalize_jwt_payload_uses_cached_admin_status(monkeypatch):
    from mcpgateway.cache.auth_cache import CachedAuthContext

    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(
        return_value=CachedAuthContext(user={"email": "cached@example.com", "is_admin": True})
    )
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "require_user_in_db", False)
    session_factory = MagicMock()
    monkeypatch.setattr(tr, "SessionLocal", session_factory)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="cached@example.com"))

    with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock, return_value=None):
        result = await tr._normalize_jwt_payload({"sub": "cached@example.com", "token_use": "session", "jti": "jti-1"})

    assert result["is_admin"] is True
    session_factory.assert_not_called()
    auth_cache.get_auth_context.assert_awaited_once_with("cached@example.com", "jti-1")


@pytest.mark.asyncio
async def test_normalize_jwt_payload_preserves_platform_admin_fast_path(monkeypatch):
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    auth_cache.set_auth_context = AsyncMock()
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", True)
    monkeypatch.setattr(tr.settings, "platform_admin_email", "platform@example.com")
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="platform@example.com"))
    monkeypatch.setattr(
        "mcpgateway.auth._get_auth_context_batched_sync",
        MagicMock(
            return_value={
                "user": None,
                "personal_team_id": None,
                "is_token_revoked": False,
            }
        ),
    )
    session_factory = MagicMock()
    monkeypatch.setattr(tr, "SessionLocal", session_factory)

    with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock, return_value=None):
        result = await tr._normalize_jwt_payload({"sub": "platform@example.com", "token_use": "session", "jti": "jti-3"})

    assert result["is_admin"] is True
    session_factory.assert_not_called()


@pytest.mark.asyncio
async def test_normalize_jwt_payload_warms_cache_after_batched_miss(monkeypatch):
    from mcpgateway.cache.auth_cache import CachedAuthContext

    cached = {}
    auth_cache = MagicMock()

    async def get_auth_context(email, jti):
        return cached.get((email, jti))

    async def set_auth_context(email, jti, context):
        cached[(email, jti)] = context

    auth_cache.get_auth_context = AsyncMock(side_effect=get_auth_context)
    auth_cache.set_auth_context = AsyncMock(side_effect=set_auth_context)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="batched@example.com"))
    monkeypatch.setattr(tr.settings, "require_user_in_db", False)
    batch_lookup = MagicMock(
        return_value={
            "user": {"email": "batched@example.com", "is_admin": True, "is_active": True},
            "personal_team_id": None,
            "is_token_revoked": False,
            "team_ids": [],
            "team_names": {},
        }
    )
    monkeypatch.setattr("mcpgateway.auth._get_auth_context_batched_sync", batch_lookup)

    with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock, return_value=None):
        first = await tr._normalize_jwt_payload({"sub": "batched@example.com", "token_use": "session", "jti": "jti-2"})
        second = await tr._normalize_jwt_payload({"sub": "batched@example.com", "token_use": "session", "jti": "jti-2"})

    assert first["is_admin"] is True
    assert second["is_admin"] is True
    batch_lookup.assert_called_once_with("batched@example.com", "jti-2", {"sub": "batched@example.com", "token_use": "session", "jti": "jti-2"})
    auth_cache.set_auth_context.assert_awaited_once()
    assert isinstance(cached[("batched@example.com", "jti-2")], CachedAuthContext)


# ---------------------------------------------------------------------------
# _resolve_jwt_user_email_for_streamable tests (issue #5215)
#
# Session tokens carry sub = EmailUser.id (a UUID); legacy/API tokens carry the
# email. The MCP transport used to treat sub as an email unconditionally, so
# session tokens produced a 401 "User not found in database" on
# /servers/{id}/mcp and empty-team public-only visibility on /mcp.
# ---------------------------------------------------------------------------

SESSION_SUB_UUID = "387e3345-7996-4496-aa2d-09729ec8b3be"


@pytest.mark.asyncio
async def test_resolve_subject_email_uuid_sub_resolves_to_email():
    """A session token's UUID sub is resolved to the user's email via the DB."""
    lookup = Mock(return_value="user@example.com")
    with patch("mcpgateway.auth._get_email_by_id_sync", lookup):
        result = await tr._resolve_jwt_user_email_for_streamable({"sub": SESSION_SUB_UUID, "token_use": "session"})

    assert result == "user@example.com"
    lookup.assert_called_once_with(SESSION_SUB_UUID)


@pytest.mark.asyncio
async def test_resolve_subject_email_legacy_sub_skips_db_lookup():
    """An email sub short-circuits before any DB round-trip (hot-path guard)."""
    lookup = Mock(return_value="should-not-be-used@example.com")
    with patch("mcpgateway.auth._get_email_by_id_sync", lookup):
        result = await tr._resolve_jwt_user_email_for_streamable({"sub": "legacy@example.com", "token_use": "api"})

    assert result == "legacy@example.com"
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_subject_email_session_token_with_email_sub():
    """Session tokens issued without a user row carry an email sub (admin.py:4273)."""
    lookup = Mock(return_value="should-not-be-used@example.com")
    with patch("mcpgateway.auth._get_email_by_id_sync", lookup):
        result = await tr._resolve_jwt_user_email_for_streamable({"sub": "admin@example.com", "token_use": "session"})

    assert result == "admin@example.com"
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_subject_email_unresolvable_uuid_returns_none():
    """An unresolvable UUID returns None so the caller can reject it explicitly.

    SECURITY: the request must fail closed on the caller's UUID-subject guard,
    never by treating the raw UUID as an email and never by silently downgrading
    it to anonymous.
    """
    with patch("mcpgateway.auth._get_email_by_id_sync", Mock(return_value=None)):
        result = await tr._resolve_jwt_user_email_for_streamable({"sub": SESSION_SUB_UUID, "token_use": "session"})

    assert result is None


@pytest.mark.asyncio
async def test_resolve_subject_email_falls_back_to_email_claim():
    """Falls back to the 'email' claim when 'sub' is absent."""
    result = await tr._resolve_jwt_user_email_for_streamable({"email": "fallback@example.com"})
    assert result == "fallback@example.com"


@pytest.mark.asyncio
async def test_resolve_subject_email_prefers_email_over_conflicting_sub():
    """SECURITY: a non-empty 'email' claim wins over 'sub' when both are present.

    Mirrors the repository's canonical email-over-sub precedence
    (mcpgateway.auth_context.get_user_email). Without this, a token with a
    forged/stale 'sub' UUID could resolve to a different principal than the
    canonical email, mismatching cache keys, team visibility, and RBAC
    (CWE-287/CWE-863).
    """
    lookup = Mock(return_value="should-not-be-used@example.com")
    with patch("mcpgateway.auth._get_email_by_id_sync", lookup):
        result = await tr._resolve_jwt_user_email_for_streamable({"email": "canonical@example.com", "sub": SESSION_SUB_UUID, "token_use": "session"})

    assert result == "canonical@example.com"
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_subject_email_non_string_email_falls_back_to_sub():
    """A malformed (non-string) 'email' claim is ignored in favor of 'sub'."""
    result = await tr._resolve_jwt_user_email_for_streamable({"email": ["not", "a", "string"], "sub": "legacy@example.com", "token_use": "api"})
    assert result == "legacy@example.com"


@pytest.mark.asyncio
async def test_resolve_subject_email_empty_email_falls_back_to_sub():
    """An empty-string 'email' claim is treated as absent and falls back to 'sub'."""
    result = await tr._resolve_jwt_user_email_for_streamable({"email": "", "sub": "legacy@example.com", "token_use": "api"})
    assert result == "legacy@example.com"


@pytest.mark.asyncio
async def test_resolve_subject_email_no_subject_returns_none():
    """A payload with no subject yields None rather than raising."""
    assert await tr._resolve_jwt_user_email_for_streamable({}) is None


@pytest.mark.asyncio
async def test_resolve_subject_email_db_error_propagates():
    """A DB failure propagates so _auth_jwt's SQLAlchemyError handler returns 503.

    SECURITY: identity resolution must fail closed. This deliberately differs
    from the fail-open revocation/user lookups later in _auth_jwt — an
    unresolvable subject means we do not know who the caller is.
    """
    # Third-Party
    from sqlalchemy.exc import SQLAlchemyError

    with patch("mcpgateway.auth._get_email_by_id_sync", Mock(side_effect=SQLAlchemyError("db down"))):
        with pytest.raises(SQLAlchemyError):
            await tr._resolve_jwt_user_email_for_streamable({"sub": SESSION_SUB_UUID, "token_use": "session"})


@pytest.mark.asyncio
async def test_normalize_jwt_payload_resolves_uuid_sub(monkeypatch):
    """The stateful-session fallback path resolves a UUID sub to the email too."""
    monkeypatch.setattr("mcpgateway.auth._get_email_by_id_sync", lambda user_id: "dev@example.com")

    raw = {"sub": SESSION_SUB_UUID, "token_use": "session"}
    with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock, return_value=["team-x"]):
        result = await _normalize_jwt_payload_ref()(raw)

    assert result["email"] == "dev@example.com"
    assert result["teams"] == ["team-x"]


def _normalize_jwt_payload_ref():
    """Return the module's _normalize_jwt_payload (kept out of the test body for import hygiene).

    Returns:
        The _normalize_jwt_payload coroutine function under test.
    """
    return tr._normalize_jwt_payload


# ---------------------------------------------------------------------------
# _auth_jwt: session-token identity resolution (issue #5215 / #5750)
# ---------------------------------------------------------------------------


def _auth_handler():
    """Build a _StreamableHttpAuthHandler over a minimal ASGI triple.

    Returns:
        A handler instance whose scope/receive/send are test doubles.
    """
    return tr._StreamableHttpAuthHandler({"type": "http", "headers": []}, AsyncMock(), AsyncMock())


@pytest.mark.asyncio
async def test_auth_jwt_session_token_keys_cache_and_lookups_by_email(monkeypatch):
    """A session token's UUID sub must never reach the auth cache or the user lookup.

    Regression guard for the sticky 401: before the fix the transport missed on a
    UUID cache key, fell through to a UUID-keyed DB lookup, then wrote the empty
    result back under that same UUID key.
    """
    handler = _auth_handler()

    monkeypatch.setattr(tr, "verify_credentials_cached", AsyncMock(return_value={"sub": SESSION_SUB_UUID, "token_use": "session", "jti": "jti-1"}))
    monkeypatch.setattr(tr._StreamableHttpAuthHandler, "_route_idp_issued_token", AsyncMock(return_value=None))
    monkeypatch.setattr("mcpgateway.auth._get_email_by_id_sync", lambda user_id: "dev@example.com")

    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    auth_cache.get_user_teams = AsyncMock(return_value=None)
    auth_cache.set_auth_context = AsyncMock()
    auth_cache.set_user_teams = AsyncMock()
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", True)

    monkeypatch.setattr(
        "mcpgateway.auth._get_auth_context_batched_sync",
        lambda email, jti, payload=None: {"user": {"email": email, "is_admin": False, "is_active": True}, "team_ids": ["team-x"], "is_token_revoked": False, "personal_team_id": None},
    )
    monkeypatch.setattr("mcpgateway.auth.resolve_session_teams", AsyncMock(return_value=["team-x"]))
    monkeypatch.setattr("mcpgateway.auth.resolve_trace_team_name", AsyncMock(return_value=None))

    assert await handler._auth_jwt(token="tok") is True

    # Every identity-keyed call must use the email, never the UUID.
    assert auth_cache.get_auth_context.await_args.args[0] == "dev@example.com"
    assert auth_cache.set_auth_context.await_args.args[0] == "dev@example.com"
    assert auth_cache.set_user_teams.await_args.args[0] == "dev@example.com:True"

    ctx = tr.user_context_var.get()
    assert ctx["email"] == "dev@example.com"
    assert ctx["teams"] == ["team-x"]


@pytest.mark.asyncio
async def test_auth_jwt_session_token_unknown_user_still_denied(monkeypatch):
    """Deny path preserved: an unresolvable UUID sub still 401s under require_user_in_db."""
    handler = _auth_handler()
    sent = []
    monkeypatch.setattr(tr._StreamableHttpAuthHandler, "_send_error", AsyncMock(side_effect=lambda **kw: (sent.append(kw), False)[1]))

    monkeypatch.setattr(tr, "verify_credentials_cached", AsyncMock(return_value={"sub": SESSION_SUB_UUID, "token_use": "session", "jti": "jti-2"}))
    monkeypatch.setattr(tr._StreamableHttpAuthHandler, "_route_idp_issued_token", AsyncMock(return_value=None))
    monkeypatch.setattr("mcpgateway.auth._get_email_by_id_sync", lambda user_id: None)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", False)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)
    monkeypatch.setattr(tr.settings, "require_user_in_db", True)
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", lambda jti: False)
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", lambda email: None)

    assert await handler._auth_jwt(token="tok") is False
    assert sent and sent[0]["detail"] == "User not found in database"


@pytest.mark.asyncio
async def test_auth_jwt_session_token_platform_admin_escape_hatch(monkeypatch):
    """Resolving sub lets the platform-admin escape hatch apply to session tokens.

    SECURITY: this is the one place the fix widens access. Before the fix a
    platform-admin session token carried a UUID that never equalled
    platform_admin_email, so the hatch could not apply.
    """
    handler = _auth_handler()

    monkeypatch.setattr(tr, "verify_credentials_cached", AsyncMock(return_value={"sub": SESSION_SUB_UUID, "token_use": "session", "is_admin": True, "jti": "jti-3"}))
    monkeypatch.setattr(tr._StreamableHttpAuthHandler, "_route_idp_issued_token", AsyncMock(return_value=None))
    monkeypatch.setattr("mcpgateway.auth._get_email_by_id_sync", lambda user_id: "admin@example.com")
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", False)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)
    monkeypatch.setattr(tr.settings, "require_user_in_db", True)
    monkeypatch.setattr(tr.settings, "platform_admin_email", "admin@example.com")
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", lambda jti: False)
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", lambda email: None)
    monkeypatch.setattr("mcpgateway.auth.resolve_session_teams", AsyncMock(return_value=None))
    monkeypatch.setattr("mcpgateway.auth.resolve_trace_team_name", AsyncMock(return_value=None))

    assert await handler._auth_jwt(token="tok") is True
    assert tr.user_context_var.get()["email"] == "admin@example.com"


@pytest.mark.asyncio
@pytest.mark.parametrize("db_is_admin, expected_admin", [(False, False), (True, True)])
async def test_auth_jwt_external_idp_admin_comes_from_db_not_cached_payload(monkeypatch, db_is_admin, expected_admin):
    """A cached external-IdP payload with a stale is_admin=True must not outlive a DB demotion."""
    handler = _auth_handler()
    payload = {"sub": "ext@example.com", "email": "ext@example.com", "token_use": "session", "source": "external_idp", "is_admin": True, "jti": "jti-ext"}

    monkeypatch.setattr(tr, "verify_credentials_cached", AsyncMock(return_value=payload))
    monkeypatch.setattr(tr._StreamableHttpAuthHandler, "_route_idp_issued_token", AsyncMock(return_value=None))
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", False)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", lambda jti: False)
    monkeypatch.setattr(
        "mcpgateway.auth._get_user_by_email_sync",
        lambda email: SimpleNamespace(
            email=email,
            is_admin=db_is_admin,
            is_active=True,
            password_hash="",
            full_name="",
            auth_provider="oidc",
            password_hash_type="",
            password_change_required=False,
            email_verified_at=None,
            created_at=None,
            updated_at=None,
        ),
    )
    monkeypatch.setattr("mcpgateway.auth.resolve_session_teams", AsyncMock(return_value=None if expected_admin else []))
    monkeypatch.setattr("mcpgateway.auth.resolve_trace_team_name", AsyncMock(return_value=None))

    assert await handler._auth_jwt(token="tok") is True
    assert tr.user_context_var.get()["is_admin"] is expected_admin


@pytest.mark.asyncio
async def test_auth_jwt_legacy_token_performs_no_subject_lookup(monkeypatch):
    """Legacy/API tokens must not incur an extra DB read on the auth hot path."""
    handler = _auth_handler()
    lookup = Mock(return_value="should-not-be-used@example.com")

    monkeypatch.setattr(tr, "verify_credentials_cached", AsyncMock(return_value={"sub": "legacy@example.com", "token_use": "api", "jti": "jti-4"}))
    monkeypatch.setattr(tr._StreamableHttpAuthHandler, "_route_idp_issued_token", AsyncMock(return_value=None))
    monkeypatch.setattr("mcpgateway.auth._get_email_by_id_sync", lookup)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", False)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)
    monkeypatch.setattr(tr.settings, "require_user_in_db", False)
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", lambda jti: False)
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", lambda email: None)
    monkeypatch.setattr("mcpgateway.auth.normalize_token_teams", lambda payload: [])
    monkeypatch.setattr("mcpgateway.auth.resolve_trace_team_name", AsyncMock(return_value=None))

    assert await handler._auth_jwt(token="tok") is True
    lookup.assert_not_called()
    assert tr.user_context_var.get()["email"] == "legacy@example.com"


# ---------------------------------------------------------------------------
# call_tool: recovered context propagation regression test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_uses_recovered_email_not_stale_contextvar(monkeypatch):
    """call_tool passes app_user_email from recovered fallback context, not stale ContextVar.

    Regression test: previously call_tool used get_user_email_from_context()
    which reads from user_context_var (stale in stateful sessions). Now it
    extracts email from the already-recovered user_context dict.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, user_context_var

    # Set ContextVar to a STALE email that should NOT be used
    stale_ctx = {"email": "stale-user@old.com", "teams": [], "is_admin": False, "is_authenticated": True}
    u_tok = user_context_var.set(stale_ctx)

    # The recovered context should provide a DIFFERENT email
    recovered_ctx = {"email": "recovered-user@new.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True}

    # Mock _get_request_context_or_default to return the recovered context
    async def fake_get_context():
        return "test-server-id", {"authorization": "Bearer token"}, recovered_ctx

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_request_context_or_default", fake_get_context)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", lambda h: None)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_scoped_permission", lambda *a, **k: True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "ok"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    invoke_mock = AsyncMock(return_value=mock_result)
    monkeypatch.setattr(tool_service, "invoke_tool", invoke_mock)

    try:
        await call_tool("test-tool", {"arg": "val"})

        # Assert invoke_tool was called with the RECOVERED email, not the stale one
        invoke_mock.assert_awaited_once()
        call_kwargs = invoke_mock.call_args.kwargs
        assert call_kwargs["app_user_email"] == "recovered-user@new.com", f"Expected recovered email but got: {call_kwargs['app_user_email']}"
        assert call_kwargs["user_email"] == "recovered-user@new.com"
        assert call_kwargs["token_teams"] == ["team-1"]
    finally:
        user_context_var.reset(u_tok)


# ---------------------------------------------------------------------------
# handle_streamable_http injection: additional coverage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_affinity_post_injects_server_id_when_params_missing(monkeypatch):
    """server_id injection creates params dict when absent from JSON-RPC body."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            pass

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))
    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    server_id = "abc-123-def-456"
    # JSON-RPC body WITHOUT params key
    original_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "id": 1})
    scope = _make_scope(f"/servers/{server_id}/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1")])
    receive = _make_receive(original_body)
    send, messages = _make_send_collector()

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b"{}"

    with patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool):
        with patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"):
            with patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class):
                with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc:
                    mock_post_rpc.return_value = mock_response

                    await wrapper.handle_streamable_http(scope, receive, send)

                    mock_post_rpc.assert_called_once()
                    posted_content = mock_post_rpc.call_args.kwargs["content"]
                    posted_json = orjson.loads(posted_content)

                    # params was created and server_id injected
                    assert "params" in posted_json
                    assert posted_json["params"]["server_id"] == server_id

    await wrapper.shutdown()


@pytest.mark.asyncio
async def test_local_affinity_post_no_injection_without_server_url(monkeypatch):
    """No server_id injection when URL does not match /servers/{id}/mcp pattern."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            pass

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    # URL without /servers/{id}/mcp pattern
    original_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1")])
    receive = _make_receive(original_body)
    send, messages = _make_send_collector()

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-1")

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b"{}"

    with patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool):
        with patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"):
            with patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class):
                with patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc:
                    mock_post_rpc.return_value = mock_response

                    await wrapper.handle_streamable_http(scope, receive, send)

                    mock_post_rpc.assert_called_once()
                    posted_content = mock_post_rpc.call_args.kwargs["content"]
                    posted_json = orjson.loads(posted_content)

                    # No server_id injected
                    assert "server_id" not in posted_json.get("params", {})

    await wrapper.shutdown()


# ---------------------------------------------------------------------------
# _rehydrate_content_items and content serialization — JSON correctness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_rehydrate_unknown_type_produces_valid_json(monkeypatch):
    """When _rehydrate_content_items encounters an unknown content type dict, it should serialize as valid JSON."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (
        call_tool,
        request_headers_var,
        types,
        user_context_var,
    )

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(
        return_value={
            "result": {
                "content": [
                    {"type": "custom_widget", "data": {"enabled": False, "count": 42}},
                ],
            },
        }
    )
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value={"status": "active", "gateway": {"url": "http://gw:9000", "id": "g1", "transport": "streamablehttp"}})

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {"arg": "val"})
        assert isinstance(result, list)
        assert len(result) == 1
        assert isinstance(result[0], types.TextContent)
        text = result[0].text
        parsed = json.loads(text)
        assert parsed["data"]["enabled"] is False
        assert "False" not in text
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_rehydrate_fallback_on_validation_error(monkeypatch):
    """When model_validate fails for a known type, fallback should produce valid JSON."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (
        call_tool,
        request_headers_var,
        types,
        user_context_var,
    )

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(
        return_value={
            "result": {
                "content": [
                    {"type": "image", "invalid_field": True, "nested": {"active": False}},
                ],
            },
        }
    )
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value={"status": "active", "gateway": {"url": "http://gw:9000", "id": "g1", "transport": "streamablehttp"}})

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, list)
        assert len(result) == 1
        assert isinstance(result[0], types.TextContent)
        text = result[0].text
        parsed = json.loads(text)
        assert parsed["invalid_field"] is True
        assert parsed["nested"]["active"] is False
        assert "False" not in text
        assert "True" not in text
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)


@pytest.mark.asyncio
async def test_call_tool_unknown_content_type_local_path(monkeypatch):
    """When local invoke returns unknown content type, it should serialize as valid JSON via orjson."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_db = MagicMock()

    # Create a mock content object with unknown type
    mock_content = MagicMock()
    mock_content.type = "unknown_custom_type"
    mock_content.model_dump = MagicMock(return_value={"type": "unknown_custom_type", "payload": {"active": False, "items": [1, 2]}})
    mock_content.annotations = None
    mock_content.meta = None

    mock_result = MagicMock()
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    result = await call_tool("mytool", {})
    assert isinstance(result, list)
    assert len(result) == 1
    assert isinstance(result[0], types.TextContent)
    text = result[0].text
    parsed = json.loads(text)
    assert parsed["payload"]["active"] is False
    assert "False" not in text


# ---------------------------------------------------------------------------
# _check_server_oauth_enforcement tests (Bug #3304)
# ---------------------------------------------------------------------------


def _make_cm_db_mock(**execute_kwargs):
    """Create a MagicMock that works as ``session = SessionLocal(); with session.begin() as db: ...``."""
    mock_session = MagicMock(**execute_kwargs)
    mock_session.begin.return_value.__enter__ = MagicMock(return_value=mock_session)
    mock_session.begin.return_value.__exit__ = MagicMock(return_value=False)
    return mock_session


def _make_fake_get_db(mock_db):
    """Create a fake async ``get_db()`` context manager that yields *mock_db*."""

    @asynccontextmanager
    async def _fake():
        yield mock_db

    return _fake


class TestCheckServerOauthEnforcement:
    """Verify per-server OAuth enforcement via _check_server_oauth_enforcement."""

    @pytest.fixture(autouse=True)
    def _reset_oauth_checked(self):
        """Reset the _oauth_checked_var ContextVar between tests."""
        token = tr._oauth_checked_var.set(False)
        yield
        tr._oauth_checked_var.reset(token)

    @pytest.mark.asyncio
    async def test_no_server_id_is_noop(self):
        """No server context → nothing to enforce."""
        await tr._check_server_oauth_enforcement("", {"is_authenticated": False})
        await tr._check_server_oauth_enforcement("default_server_id", {"is_authenticated": False})

    @pytest.mark.asyncio
    async def test_authenticated_user_passes(self):
        """Authenticated callers are never blocked by oauth_enabled."""
        await tr._check_server_oauth_enforcement("abc123", {"is_authenticated": True})

    @pytest.mark.asyncio
    async def test_unauthenticated_oauth_enabled_raises(self, monkeypatch):
        """Unauthenticated caller + oauth_enabled server → OAuthRequiredError."""
        mock_server = MagicMock()
        mock_server.oauth_enabled = True

        mock_db = MagicMock()
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

        with pytest.raises(OAuthRequiredError, match="OAuth authentication") as exc_info:
            await tr._check_server_oauth_enforcement("abc123", {"is_authenticated": False})
        assert exc_info.value.server_id == "abc123"

    @pytest.mark.asyncio
    async def test_unauthenticated_oauth_disabled_passes(self, monkeypatch):
        """Unauthenticated caller + oauth_enabled=False → allowed (permissive mode)."""
        mock_server = MagicMock()
        mock_server.oauth_enabled = False

        mock_db = MagicMock()
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

        await tr._check_server_oauth_enforcement("abc123", {"is_authenticated": False})

    @pytest.mark.asyncio
    async def test_server_not_found_passes(self, monkeypatch):
        """Non-existent server → no enforcement (handled elsewhere)."""
        mock_db = MagicMock()
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

        await tr._check_server_oauth_enforcement("abc123", {"is_authenticated": False})

    @pytest.mark.asyncio
    async def test_none_user_context_treated_as_unauthenticated(self, monkeypatch):
        """None user_context → treated as unauthenticated."""
        mock_server = MagicMock()
        mock_server.oauth_enabled = True

        mock_db = MagicMock()
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

        with pytest.raises(OAuthRequiredError, match="OAuth authentication"):
            await tr._check_server_oauth_enforcement("abc123", None)


# ---------------------------------------------------------------------------
# streamable_http_auth: per-server OAuth enforcement in permissive mode (#3304)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "forwarding,prefix,origin",
    [
        ([], "", "http://gateway.example:8080"),
        ([(b"x-forwarded-proto", b"https"), (b"x-forwarded-host", b"gateway.example:8443")], "/edge", "https://gateway.example:8443"),
    ],
)
async def test_streamable_http_auth_rejects_unauthenticated_oauth_server(monkeypatch, forwarding, prefix, origin):
    """Permissive mode rejects unauthenticated requests to servers with oauth_enabled=True."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_server = MagicMock()
    mock_server.oauth_enabled = True

    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

    scope = _make_scope("/servers/abc123def/mcp", headers=[(b"host", b"gateway.example:8080"), *forwarding])
    scope.update(scheme="http", root_path=f"{prefix}/servers/abc123def/mcp", app_root_path=prefix)
    called = []

    async def send(msg):
        called.append(msg)

    async def app(normalized_scope, receive, send):
        assert await streamable_http_auth(normalized_scope, receive, send) is False

    token = tr._oauth_checked_var.set(False)
    try:
        await ForwardedOriginMiddleware(app, "127.0.0.1")(scope, None, send)
    finally:
        tr._oauth_checked_var.reset(token)
    assert len(called) == 2  # response start + body
    assert called[0]["status"] == 401
    # Verify WWW-Authenticate includes resource_metadata URL per RFC 9728
    www_auth = dict(called[0].get("headers", [])).get(b"www-authenticate", b"").decode()
    assert f'resource_metadata="{origin}{prefix}/.well-known/oauth-protected-resource/servers/abc123def/mcp"' in www_auth


@pytest.mark.asyncio
async def test_streamable_http_auth_uses_request_path_without_changing_scope(monkeypatch):
    """An app-relative path enforces OAuth without replacing the root-prefixed scope path."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_server = MagicMock()
    mock_server.oauth_enabled = True

    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

    public_path = "/gateway/servers/abc123def/mcp"
    scope = _make_scope(public_path)
    scope["root_path"] = "/gateway"
    called = []

    async def send(msg):
        called.append(msg)

    token = tr._oauth_checked_var.set(False)
    try:
        result = await streamable_http_auth(scope, None, send, request_path="/servers/abc123def/mcp")
    finally:
        tr._oauth_checked_var.reset(token)

    assert result is False
    assert called and called[0]["status"] == 401
    assert scope["path"] == public_path


@pytest.mark.asyncio
async def test_streamable_http_auth_rejects_unauthenticated_oauth_server_on_get(monkeypatch):
    """#4205 parity guard: GET to an oauth_enabled server must 401, not 405.

    Without this guard, a future change that moved the 405 shortcut in front
    of the OAuth layer would silently expose oauth_enabled servers via 405
    + `Allow: POST, DELETE` to unauthenticated callers, even with
    `MCP_REQUIRE_AUTH=false`.
    """
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_server = MagicMock()
    mock_server.oauth_enabled = True

    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

    scope = _make_scope("/servers/abc123def/mcp", method="GET")
    called = []

    async def send(msg):
        called.append(msg)

    token = tr._oauth_checked_var.set(False)
    try:
        result = await streamable_http_auth(scope, None, send)
    finally:
        tr._oauth_checked_var.reset(token)
    assert result is False
    assert called and called[0]["status"] == 401
    # Must not leak an `Allow: POST, DELETE` header here — that would only be
    # emitted by the 405 branch, which must never run before OAuth enforcement.
    hdrs = dict(called[0].get("headers", []))
    assert b"allow" not in {k.lower() if isinstance(k, (bytes, bytearray)) else k for k in hdrs}


@pytest.mark.asyncio
async def test_streamable_http_auth_allows_unauthenticated_non_oauth_server(monkeypatch):
    """Permissive mode allows unauthenticated requests to servers without oauth_enabled."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_server = MagicMock()
    mock_server.oauth_enabled = False

    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

    scope = _make_scope("/servers/abc123def/mcp")
    called = []

    async def send(msg):
        called.append(msg)

    token = tr._oauth_checked_var.set(False)
    try:
        result = await streamable_http_auth(scope, None, send)
    finally:
        tr._oauth_checked_var.reset(token)
    assert result is True
    assert called == []


@pytest.mark.asyncio
async def test_streamable_http_auth_allows_authenticated_oauth_server(monkeypatch):
    """Authenticated requests to oauth_enabled servers pass through normally."""

    async def fake_verify(token):
        return {
            "sub": "user@example.com",
            "teams": ["team1"],
            "user": {"is_admin": False},
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    # Mock auth_cache to return valid membership (skip DB lookup)
    mock_auth_cache = MagicMock()
    mock_auth_cache.get_team_membership_valid_sync.return_value = True

    scope = _make_scope("/servers/abc123def/mcp", headers=[(b"authorization", b"Bearer valid-token")])
    called = []

    async def send(msg):
        called.append(msg)

    with patch("mcpgateway.cache.auth_cache.get_auth_cache", return_value=mock_auth_cache):
        result = await streamable_http_auth(scope, None, send)
    assert result is True
    assert called == []

    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("is_authenticated") is True


@pytest.mark.asyncio
async def test_oauth_access_token_context_preserves_exp(monkeypatch):
    """Verified OAuth claims should preserve exp for Rust session auth reuse."""
    token_exp = 1_800_000_000
    mock_server = MagicMock()
    mock_server.oauth_enabled = True
    mock_server.oauth_config_approved = True
    mock_server.oauth_config_generation = "approved-generation"
    mock_server.oauth_config = {
        "authorization_servers": ["https://issuer.example.com"],
        "resource": "https://gateway.example.com/servers/oauth-server/mcp",
    }
    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_oauth_access_token", AsyncMock(return_value={"email": "user@example.com", "exp": token_exp}))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._persist_learned_server_audience", MagicMock())

    mock_user = MagicMock()
    mock_user.is_active = True
    mock_user.is_admin = False
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", MagicMock(return_value=mock_user))
    monkeypatch.setattr("mcpgateway.auth._resolve_teams_from_db", AsyncMock(return_value=["team-a"]))

    scope = _make_scope("/gateway/servers/oauth-server/mcp")
    scope["root_path"] = "/gateway"
    handler = tr._StreamableHttpAuthHandler(scope=scope, receive=AsyncMock(), send=AsyncMock(), request_path="/servers/oauth-server/mcp")

    result = await handler._try_oauth_access_token(
        "oauth-token",
        {"iss": "https://issuer.example.com"},
    )

    assert result is tr.OAuthAuthResult.SUCCESS
    assert tr.user_context_var.get()["exp"] == token_exp
    assert scope["path"] == "/gateway/servers/oauth-server/mcp"


@pytest.mark.asyncio
async def test_streamable_http_auth_returns_503_on_db_failure(monkeypatch):
    """Middleware returns 503 when DB is unavailable (OAuthEnforcementUnavailableError)."""
    # Third-Party
    from sqlalchemy.exc import OperationalError

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_db = MagicMock()
    mock_db.execute.side_effect = OperationalError("SELECT ...", {}, Exception("connection refused"))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

    scope = _make_scope("/servers/abc123def/mcp")
    called = []

    async def send(msg):
        called.append(msg)

    token = tr._oauth_checked_var.set(False)
    try:
        result = await streamable_http_auth(scope, None, send)
    finally:
        tr._oauth_checked_var.reset(token)
    assert result is False
    assert len(called) == 2  # response start + body
    assert called[0]["status"] == 503


# ---------------------------------------------------------------------------
# _check_server_oauth_enforcement: DB failure paths (fail-closed)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_server_oauth_enforcement_db_query_failure_raises(monkeypatch):
    """DB query failure wraps in OAuthEnforcementUnavailableError — fail-closed."""
    # Third-Party
    from sqlalchemy.exc import OperationalError

    token = tr._oauth_checked_var.set(False)
    try:
        mock_db = MagicMock()
        mock_db.execute.side_effect = OperationalError("SELECT ...", {}, Exception("connection refused"))

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

        with pytest.raises(OAuthEnforcementUnavailableError) as exc_info:
            await tr._check_server_oauth_enforcement("abc123", {"is_authenticated": False})
        assert exc_info.value.server_id == "abc123"
        assert isinstance(exc_info.value.__cause__, OperationalError)
    finally:
        tr._oauth_checked_var.reset(token)


# ---------------------------------------------------------------------------
# Handler-level OAuth enforcement (lines 1330, 1432, 1491, 1563, 1656)
# These exercise the _check_server_oauth_enforcement call inside each handler
# when _should_enforce_streamable_rbac returns True (user_context has
# "is_authenticated" key).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_tools_oauth_enforcement_with_authenticated_context(monkeypatch):
    """list_tools calls _check_server_oauth_enforcement when middleware context is present (line 1330)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_tools, server_id_var, tool_service, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_db = MagicMock()
    mock_tool = MagicMock()
    mock_tool.name = "t"
    mock_tool.description = "desc"
    mock_tool.input_schema = {"type": "object"}
    mock_tool.output_schema = None
    mock_tool.annotations = {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "list_server_tools", AsyncMock(return_value=[mock_tool]))

    # Authenticated context triggers _should_enforce_streamable_rbac → True
    ctx_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    sid_token = server_id_var.set("test-server")

    with patch.object(tr, "_check_server_oauth_enforcement") as mock_check:
        result = await list_tools()

    mock_check.assert_called_once_with("test-server", {"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    assert len(result) == 1
    assert result[0].name == "t"

    user_context_var.reset(ctx_token)
    server_id_var.reset(sid_token)


@pytest.mark.asyncio
async def test_list_prompts_oauth_enforcement_with_authenticated_context(monkeypatch):
    """list_prompts calls _check_server_oauth_enforcement when middleware context is present (line 1432)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_prompts, server_id_var, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_db = MagicMock()
    mock_prompt = MagicMock()
    mock_prompt.name = "p"
    mock_prompt.description = "prompt desc"
    mock_prompt.arguments = []

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tr.prompt_service, "list_server_prompts", AsyncMock(return_value=[mock_prompt]))

    ctx_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    sid_token = server_id_var.set("test-server")

    with patch.object(tr, "_check_server_oauth_enforcement") as mock_check:
        result = await list_prompts()

    mock_check.assert_called_once_with("test-server", {"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    assert len(result) == 1
    assert result[0].name == "p"

    user_context_var.reset(ctx_token)
    server_id_var.reset(sid_token)


@pytest.mark.asyncio
async def test_get_prompt_oauth_enforcement_with_authenticated_context(monkeypatch):
    """get_prompt calls _check_server_oauth_enforcement when middleware context is present (line 1491)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt, server_id_var, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_db = MagicMock()
    mock_message = MagicMock()
    mock_message.model_dump.return_value = {"role": "user", "content": {"type": "text", "text": "hi"}}
    mock_result = MagicMock()
    mock_result.messages = [mock_message]
    mock_result.description = "test prompt"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tr.prompt_service, "get_prompt", AsyncMock(return_value=mock_result))

    ctx_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    sid_token = server_id_var.set("test-server")

    with patch.object(tr, "_check_server_oauth_enforcement") as mock_check:
        result = await get_prompt("test-prompt", None)

    mock_check.assert_called_once_with("test-server", {"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    assert result.description == "test prompt"

    user_context_var.reset(ctx_token)
    server_id_var.reset(sid_token)


@pytest.mark.asyncio
async def test_list_resources_oauth_enforcement_with_authenticated_context(monkeypatch):
    """list_resources calls _check_server_oauth_enforcement when middleware context is present (line 1563)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resources, server_id_var, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_db = MagicMock()
    mock_resource = MagicMock()
    mock_resource.uri = "file:///test"
    mock_resource.name = "r"
    mock_resource.description = "resource desc"
    mock_resource.mime_type = "text/plain"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tr.resource_service, "list_server_resources", AsyncMock(return_value=[mock_resource]))

    ctx_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    sid_token = server_id_var.set("test-server")

    with patch.object(tr, "_check_server_oauth_enforcement") as mock_check:
        result = await list_resources()

    mock_check.assert_called_once_with("test-server", {"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    assert len(result) == 1
    assert result[0].name == "r"

    user_context_var.reset(ctx_token)
    server_id_var.reset(sid_token)


@pytest.mark.asyncio
async def test_read_resource_oauth_enforcement_with_authenticated_context(monkeypatch):
    """read_resource calls _check_server_oauth_enforcement when middleware context is present (line 1656)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import read_resource, server_id_var, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_db = MagicMock()
    mock_result = MagicMock()
    mock_result.blob = None
    mock_result.text = "hello"

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tr.resource_service, "read_resource", AsyncMock(return_value=mock_result))

    ctx_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    sid_token = server_id_var.set("test-server")

    with patch.object(tr, "_check_server_oauth_enforcement") as mock_check:
        result = await read_resource("file:///test")

    mock_check.assert_called_once_with("test-server", {"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    assert _read_content(result) == "hello"

    user_context_var.reset(ctx_token)
    server_id_var.reset(sid_token)


@pytest.mark.asyncio
async def test_call_tool_oauth_enforcement_with_authenticated_context(monkeypatch):
    """call_tool calls _check_server_oauth_enforcement in permissive mode."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(
            return_value=(
                "test-server",
                {},
                {"email": "user@test.com", "teams": ["t1"], "is_admin": False, "is_authenticated": True},
            )
        ),
    )
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", lambda _headers: None)

    mock_db = MagicMock()
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "ok"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result = MagicMock()
    mock_result.content = [mock_content]
    mock_result.structured_content = None
    mock_result.model_dump = lambda by_alias=True: {}

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    with patch.object(tr, "_check_server_oauth_enforcement") as mock_check:
        await call_tool("mytool", {"foo": "bar"})

    mock_check.assert_called_once_with("test-server", {"email": "user@test.com", "teams": ["t1"], "is_admin": False, "is_authenticated": True})


@pytest.mark.asyncio
async def test_list_resource_templates_oauth_enforcement_with_authenticated_context(monkeypatch):
    """list_resource_templates calls _check_server_oauth_enforcement in permissive mode."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resource_templates, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_db = MagicMock()
    mock_template = MagicMock()
    mock_template.model_dump = MagicMock(return_value={"uri_template": "file:///{path}", "name": "Files"})

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tr.resource_service, "list_resource_templates", AsyncMock(return_value=[mock_template]))

    ctx_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    sid_token = tr.server_id_var.set("test-server")

    with patch.object(tr, "_check_server_oauth_enforcement") as mock_check:
        result = await list_resource_templates()

    mock_check.assert_called_once_with("test-server", {"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})
    assert len(result) == 1

    user_context_var.reset(ctx_token)
    tr.server_id_var.reset(sid_token)


# ---------------------------------------------------------------------------
# _build_resource_metadata_url tests
# ---------------------------------------------------------------------------


class TestBuildResourceMetadataUrl:
    """Verify RFC 9728 resource metadata URL construction from ASGI scope."""

    def test_host_header(self):
        """Uses host header when present."""
        scope = _make_scope("/servers/s1/mcp", headers=[(b"host", b"example.com")])
        url = tr._build_resource_metadata_url(scope, "s1")
        assert url == "https://example.com/.well-known/oauth-protected-resource/servers/s1/mcp"

    def test_x_forwarded_proto(self):
        """Use the normalized scope scheme."""
        scope = _make_scope("/servers/s1/mcp", headers=[(b"host", b"example.com"), (b"x-forwarded-proto", b"http")])
        url = tr._build_resource_metadata_url(scope, "s1")
        assert url == "https://example.com/.well-known/oauth-protected-resource/servers/s1/mcp"

    def test_server_tuple_fallback(self):
        """Falls back to scope["server"] tuple when no host header."""
        scope: Scope = {
            "type": "http",
            "method": "POST",
            "path": "/servers/s1/mcp",
            "headers": [],
            "modified_path": "/servers/s1/mcp",
            "scheme": "https",
            "server": ("10.0.0.1", 8443),
        }
        url = tr._build_resource_metadata_url(scope, "s1")
        assert url == "https://10.0.0.1:8443/.well-known/oauth-protected-resource/servers/s1/mcp"

    def test_server_tuple_standard_port_https(self):
        """Standard HTTPS port (443) is excluded from host."""
        scope: Scope = {
            "type": "http",
            "method": "POST",
            "path": "/servers/s1/mcp",
            "headers": [],
            "modified_path": "/servers/s1/mcp",
            "scheme": "https",
            "server": ("example.com", 443),
        }
        url = tr._build_resource_metadata_url(scope, "s1")
        assert url == "https://example.com/.well-known/oauth-protected-resource/servers/s1/mcp"

    def test_server_tuple_standard_port_http(self):
        """Standard HTTP port (80) is excluded from host."""
        scope: Scope = {
            "type": "http",
            "method": "POST",
            "path": "/servers/s1/mcp",
            "headers": [],
            "modified_path": "/servers/s1/mcp",
            "scheme": "http",
            "server": ("example.com", 80),
        }
        url = tr._build_resource_metadata_url(scope, "s1")
        assert url == "http://example.com/.well-known/oauth-protected-resource/servers/s1/mcp"

    def test_server_tuple_nonstandard_port_included(self):
        """Non-standard port (e.g. 443 on HTTP) is included in host."""
        scope: Scope = {
            "type": "http",
            "method": "POST",
            "path": "/servers/s1/mcp",
            "headers": [],
            "modified_path": "/servers/s1/mcp",
            "scheme": "http",
            "server": ("example.com", 443),
        }
        url = tr._build_resource_metadata_url(scope, "s1")
        assert url == "http://example.com:443/.well-known/oauth-protected-resource/servers/s1/mcp"

    def test_root_path_included(self):
        """Includes root_path for deployments behind a reverse proxy with a path prefix."""
        scope: Scope = {
            "type": "http",
            "method": "POST",
            "path": "/servers/s1/mcp",
            "headers": [(b"host", b"example.com")],
            "modified_path": "/servers/s1/mcp",
            "scheme": "https",
            "server": ("example.com", 443),
            "root_path": "/gateway/v1",
        }
        url = tr._build_resource_metadata_url(scope, "s1")
        assert url == "https://example.com/gateway/v1/.well-known/oauth-protected-resource/servers/s1/mcp"

    def test_root_path_trailing_slash_stripped(self):
        """Trailing slash on root_path does not produce double slash."""
        scope: Scope = {
            "type": "http",
            "method": "POST",
            "path": "/servers/s1/mcp",
            "headers": [(b"host", b"example.com")],
            "modified_path": "/servers/s1/mcp",
            "scheme": "https",
            "server": ("example.com", 443),
            "root_path": "/gateway/v1/",
        }
        url = tr._build_resource_metadata_url(scope, "s1")
        assert url == "https://example.com/gateway/v1/.well-known/oauth-protected-resource/servers/s1/mcp"

    def test_empty_root_path_no_prefix(self):
        """Empty root_path produces no prefix (default deployment)."""
        scope = _make_scope("/servers/s1/mcp", headers=[(b"host", b"example.com")])
        url = tr._build_resource_metadata_url(scope, "s1")
        assert "//." not in url  # no double-slash before .well-known
        assert url == "https://example.com/.well-known/oauth-protected-resource/servers/s1/mcp"

    def test_empty_on_failure(self):
        """Returns empty string when no host info is available."""
        scope: Scope = {
            "type": "http",
            "method": "POST",
            "path": "/servers/s1/mcp",
            "headers": [],
            "modified_path": "/servers/s1/mcp",
            "scheme": "https",
        }
        url = tr._build_resource_metadata_url(scope, "s1")
        assert url == ""

    def test_ipv6_address_bracketed(self):
        """IPv6 addresses are wrapped in brackets per RFC 2732."""
        scope: Scope = {
            "type": "http",
            "method": "POST",
            "path": "/servers/s1/mcp",
            "headers": [],
            "modified_path": "/servers/s1/mcp",
            "scheme": "https",
            "server": ("::1", 4444),
        }
        url = tr._build_resource_metadata_url(scope, "s1")
        assert url == "https://[::1]:4444/.well-known/oauth-protected-resource/servers/s1/mcp"

    def test_ipv6_address_standard_port(self):
        """IPv6 on standard port omits port but keeps brackets."""
        scope: Scope = {
            "type": "http",
            "method": "POST",
            "path": "/servers/s1/mcp",
            "headers": [],
            "modified_path": "/servers/s1/mcp",
            "scheme": "https",
            "server": ("::1", 443),
        }
        url = tr._build_resource_metadata_url(scope, "s1")
        assert url == "https://[::1]/.well-known/oauth-protected-resource/servers/s1/mcp"


# ---------------------------------------------------------------------------
# _oauth_checked_var caching test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_checked_var_caching(monkeypatch):
    """Second call to _check_server_oauth_enforcement skips DB when _oauth_checked_var is True."""
    mock_db = MagicMock()
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

    token = tr._oauth_checked_var.set(False)
    try:
        # First call: DB is accessed
        mock_server = MagicMock()
        mock_server.oauth_enabled = False
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server

        await tr._check_server_oauth_enforcement("abc123", {"is_authenticated": False})
        assert mock_db.execute.call_count == 1

        # Second call: _oauth_checked_var is True, DB is NOT accessed again
        mock_db.execute.reset_mock()
        await tr._check_server_oauth_enforcement("abc123", {"is_authenticated": False})
        mock_db.execute.assert_not_called()
    finally:
        tr._oauth_checked_var.reset(token)


@pytest.mark.asyncio
async def test_streamable_http_auth_resets_oauth_checked_var(monkeypatch):
    """streamable_http_auth resets _oauth_checked_var so keep-alive requests re-check."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)

    mock_server = MagicMock()
    mock_server.oauth_enabled = True

    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

    # Simulate a stale True left over from a previous request on the same task context
    token = tr._oauth_checked_var.set(True)
    try:
        scope = _make_scope("/servers/abc123def/mcp")
        called = []

        async def send(msg):
            called.append(msg)

        result = await streamable_http_auth(scope, None, send)
        # Must still reject: the reset means the DB is re-checked
        assert result is False
        assert called[0]["status"] == 401
    finally:
        tr._oauth_checked_var.reset(token)


# ---------------------------------------------------------------------------
# Handler-level OAuth enforcement: set_logging_level and complete (#3304)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_logging_level_oauth_enforcement_with_authenticated_context(monkeypatch):
    """set_logging_level calls _check_server_oauth_enforcement in permissive mode."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(
            return_value=(
                "test-server",
                {},
                {"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": True},
            )
        ),
    )
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(tr.logging_service, "set_level", AsyncMock())

    with patch.object(tr, "_check_server_oauth_enforcement") as mock_check:
        await set_logging_level(None, types.SetLevelRequestParams(level="info"))

    mock_check.assert_called_once_with("test-server", {"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": True})


@pytest.mark.asyncio
async def test_complete_oauth_enforcement_with_authenticated_context(monkeypatch):
    """complete calls _check_server_oauth_enforcement in permissive mode."""
    monkeypatch.setattr(tr, "_check_streamable_permission", AsyncMock(return_value=True))
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(
            return_value=(
                "test-server",
                {},
                {"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False},
            )
        ),
    )

    mock_db = MagicMock()

    @asynccontextmanager
    async def fake_get_db():
        yield mock_db

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tr.completion_service, "handle_completion", AsyncMock(return_value={"completion": {"values": ["val1"], "total": 1, "hasMore": False}}))

    mock_ref = MagicMock()
    mock_ref.model_dump.return_value = {"type": "ref/prompt", "name": "test"}
    mock_arg = MagicMock()
    mock_arg.model_dump.return_value = {"name": "arg1", "value": "v"}

    with patch.object(tr, "_check_server_oauth_enforcement") as mock_check:
        await complete(mock_ref, mock_arg)

    mock_check.assert_called_once_with("test-server", {"email": "user@test.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False})


@pytest.mark.asyncio
async def test_set_logging_level_oauth_enforcement_rejects_unauthenticated(monkeypatch):
    """OAuthRequiredError propagates out of set_logging_level (not swallowed)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=("oauth-server", {}, {"is_authenticated": False})),
    )

    mock_server = MagicMock()
    mock_server.oauth_enabled = True
    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

    token = tr._oauth_checked_var.set(False)
    try:
        with pytest.raises(OAuthRequiredError):
            await set_logging_level(None, types.SetLevelRequestParams(level="info"))
    finally:
        tr._oauth_checked_var.reset(token)


@pytest.mark.asyncio
async def test_complete_oauth_enforcement_rejects_unauthenticated(monkeypatch):
    """OAuthRequiredError propagates out of complete (not swallowed by broad except)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=("oauth-server", {}, {"is_authenticated": False})),
    )

    mock_server = MagicMock()
    mock_server.oauth_enabled = True
    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = mock_server
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", _make_fake_get_db(mock_db))

    mock_ref = MagicMock()
    mock_ref.model_dump.return_value = {"type": "ref/prompt", "name": "test"}
    mock_arg = MagicMock()
    mock_arg.model_dump.return_value = {"name": "arg1", "value": "v"}

    token = tr._oauth_checked_var.set(False)
    try:
        with pytest.raises(OAuthRequiredError):
            await complete(mock_ref, mock_arg)
    finally:
        tr._oauth_checked_var.reset(token)


# ---------------------------------------------------------------------------
# _build_resource_metadata_url: additional coverage
# ---------------------------------------------------------------------------


def test_build_resource_metadata_url_missing_scheme_fallback():
    """A missing scheme falls back to HTTPS."""
    scope = {
        "type": "http",
        "headers": [
            (b"x-forwarded-proto", b"ftp"),
            (b"host", b"example.com"),
        ],
    }
    url = tr._build_resource_metadata_url(scope, "srv-1")
    assert url.startswith("https://")
    assert "/servers/srv-1/mcp" in url


def test_build_resource_metadata_url_exception_returns_empty():
    """When scope is completely broken, function returns empty string (lines 493-494)."""
    url = tr._build_resource_metadata_url(None, "srv-1")
    assert url == ""


# ---------------------------------------------------------------------------
# _check_streamable_permission: exception path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_streamable_permission_exception_returns_false(monkeypatch):
    """RBAC check exception should log warning and return False (line 598)."""

    @asynccontextmanager
    async def exploding_db():
        raise RuntimeError("DB gone")
        yield  # required for generator syntax

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", exploding_db)

    result = await tr._check_streamable_permission(
        user_context={"email": "user@example.com", "teams": ["t1"], "is_admin": False, "is_authenticated": True},
        permission="tools.execute",
    )
    assert result is False


# ---------------------------------------------------------------------------
# _claim_streamable_session_owner: exception path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claim_streamable_session_owner_exception_returns_none(monkeypatch):
    """Registry exception should log warning and return None (line 641)."""
    session_registry = MagicMock()
    session_registry.claim_session_owner = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_shared_session_registry", lambda: session_registry)

    result = await tr._claim_streamable_session_owner("sess-1", "user@example.com")
    assert result is None


# ---------------------------------------------------------------------------
# _validate_streamable_session_access: exception paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_validate_session_access_get_owner_exception(monkeypatch):
    """get_session_owner exception should return 403 (line 684)."""
    session_registry = MagicMock()
    session_registry.get_session_owner = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_shared_session_registry", lambda: session_registry)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    allowed, status, detail = await tr._validate_streamable_session_access(
        mcp_session_id="sess-abc",
        user_context={"email": "dev@example.com", "is_admin": False, "is_authenticated": True},
        rpc_method="ping",
    )
    assert allowed is False
    assert status == 403
    assert "unavailable" in detail.lower()


@pytest.mark.asyncio
async def test_validate_session_access_session_exists_exception(monkeypatch):
    """session_exists exception should return 403 (line 697)."""
    session_registry = MagicMock()
    session_registry.get_session_owner = AsyncMock(return_value=None)
    session_registry.session_exists = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_shared_session_registry", lambda: session_registry)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    allowed, status, detail = await tr._validate_streamable_session_access(
        mcp_session_id="sess-xyz",
        user_context={"email": "dev@example.com", "is_admin": False, "is_authenticated": True},
        rpc_method="tools/call",
    )
    assert allowed is False
    assert status == 403
    assert "unavailable" in detail.lower()


# ---------------------------------------------------------------------------
# Session owner mismatch warning (line 2529)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_owner_mismatch_logs_warning(monkeypatch, caplog):
    """When _claim_streamable_session_owner returns a different owner, a warning is logged (line 2529)."""
    # Standard
    import logging

    # _claim returns a DIFFERENT owner than the requester (non-admin)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._claim_streamable_session_owner", AsyncMock(return_value="actual_owner@example.com"))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send):
            send_func = send
            # Emit a session ID in the response to trigger the ownership code
            await send_func(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"mcp-session-id", b"new-session-id")],
                }
            )
            await send_func({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    send, _messages = _make_send_collector()
    scope = _make_scope("/mcp", method="POST", headers=[])

    mock_pool = MagicMock()
    mock_pool.register_session_owner = AsyncMock()

    with patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool):
        with patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-1"):
            token = tr.user_context_var.set(
                {
                    "email": "requester@example.com",
                    "teams": ["t1"],
                    "is_authenticated": True,
                    "is_admin": False,
                }
            )
            try:
                with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
                    await wrapper.handle_streamable_http(scope, _make_receive(b""), send)
            finally:
                tr.user_context_var.reset(token)

    await wrapper.shutdown()
    assert any("Session owner mismatch" in msg for msg in caplog.messages)


# ---------------------------------------------------------------------------
# streamable_http_auth: SQLAlchemyError returns 503
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_auth_sqlalchemy_error_returns_503(monkeypatch):
    """SQLAlchemyError during JWT team resolution returns 503."""
    # Third-Party
    from sqlalchemy.exc import SQLAlchemyError

    async def fake_verify(token):
        return {
            "sub": "user@example.com",
            "email": "user@example.com",
            "teams": ["team-1"],
            "is_admin": False,
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)

    # normalize_token_teams is imported locally from mcpgateway.auth
    monkeypatch.setattr(
        "mcpgateway.auth.normalize_token_teams",
        MagicMock(side_effect=SQLAlchemyError("DB connection lost")),
    )

    scope = _make_scope(
        "/servers/1/mcp",
        headers=[(b"authorization", b"Bearer good-token")],
    )
    sent = []

    async def send(msg):
        sent.append(msg)

    result = await streamable_http_auth(scope, None, send)

    assert result is False
    assert sent and sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 503


@pytest.mark.asyncio
async def test_streamable_http_auth_unexpected_exception_returns_401(monkeypatch):
    """Unexpected (non-HTTPException, non-SQLAlchemy) error during JWT auth returns 401."""

    async def fake_verify(token):
        raise RuntimeError("Something completely unexpected")

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)

    scope = _make_scope(
        "/servers/1/mcp",
        headers=[(b"authorization", b"Bearer bad-token")],
    )
    sent = []

    async def send(msg):
        sent.append(msg)

    result = await streamable_http_auth(scope, None, send)

    assert result is False
    assert sent and sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 401


# ── Token scope enforcement tests ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_call_tool_denied_by_token_scope(monkeypatch):
    """Token with tools.read but not tools.execute should be denied call_tool via scope check."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(
            return_value=(
                "server-1",
                {},
                {"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True, "scoped_permissions": ["servers.use", "tools.read"]},
            )
        ),
    )
    # RBAC would allow, but token scope should deny
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", lambda _headers: None)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock())

    with pytest.raises(PermissionError, match="Access denied"):
        await call_tool("mytool", {"foo": "bar"})

    tool_service.invoke_tool.assert_not_called()


@pytest.mark.asyncio
async def test_call_tool_allowed_by_token_scope(monkeypatch):
    """Token with tools.execute in scope should be allowed."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(
            return_value=(
                "server-1",
                {},
                {"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True, "scoped_permissions": ["servers.use", "tools.execute"]},
            )
        ),
    )
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", lambda _headers: None)
    # Third-Party
    import mcp_types as mcp_types

    tool_result = MagicMock()
    tool_result.content = [mcp_types.TextContent(type="text", text="ok")]
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=tool_result))

    await call_tool("mytool", {"foo": "bar"})
    tool_service.invoke_tool.assert_called_once()


@pytest.mark.asyncio
async def test_call_tool_allowed_with_empty_scoped_permissions(monkeypatch):
    """Token with no scoped permissions (defer to RBAC) should be allowed if RBAC passes."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(
            return_value=(
                "server-1",
                {},
                {"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True},
            )
        ),
    )
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", lambda _headers: None)
    tool_result = MagicMock()
    tool_result.content = [mcp_types.TextContent(type="text", text="ok")]
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=tool_result))

    await call_tool("mytool", {"foo": "bar"})
    tool_service.invoke_tool.assert_called_once()


# ---------------------------------------------------------------------------
# Regression tests for context propagation and RBAC fixes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_should_enforce_streamable_rbac_false_for_unauthenticated():
    """_should_enforce_streamable_rbac must return False when is_authenticated is False.

    Regression: the original implementation checked key existence
    (``"is_authenticated" in user_context``) instead of the value, so a
    context with ``is_authenticated: False`` would incorrectly trigger RBAC.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _should_enforce_streamable_rbac

    # Unauthenticated context (set by middleware for public access)
    assert _should_enforce_streamable_rbac({"email": None, "teams": [], "is_authenticated": False, "is_admin": False}) is False

    # Authenticated context — RBAC should be enforced
    assert _should_enforce_streamable_rbac({"email": "user@example.com", "teams": ["t1"], "is_authenticated": True, "is_admin": False}) is True

    # Empty dict (default ContextVar value) — no RBAC
    assert _should_enforce_streamable_rbac({}) is False

    # None — no RBAC
    assert _should_enforce_streamable_rbac(None) is False


@pytest.mark.asyncio
async def test_get_request_context_reads_scope_context(monkeypatch):
    """_get_request_context_or_default reads _mcpgateway_context from ASGI scope.

    Regression: ContextVars set by the middleware are lost when the MCP SDK
    dispatches handlers in tasks spawned from its startup-time task group.
    The fix stores context on scope["_mcpgateway_context"] before SDK dispatch
    and reads it back in _get_request_context_or_default.
    """
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var

    # Ensure ContextVars are at defaults (simulating SDK task context)
    token = server_id_var.set("default_server_id")

    injected_user_context = {"email": "pub@example.com", "teams": [], "is_authenticated": True, "is_admin": False}
    injected_headers = {"authorization": "Bearer tok123"}
    injected_server_id = "abc123def456"  # pragma: allowlist secret

    mock_scope = {
        _MCPGATEWAY_CONTEXT_KEY: {
            "server_id": injected_server_id,
            "request_headers": injected_headers,
            "user_context": injected_user_context,
        }
    }

    mock_request = MagicMock()
    mock_request.scope = mock_scope

    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            sid, headers, user = await _get_request_context_or_default()

            assert sid == injected_server_id
            assert headers == injected_headers
            assert user == injected_user_context
    finally:
        server_id_var.reset(token)


@pytest.mark.asyncio
async def test_get_request_context_scope_fallback_to_reauth(monkeypatch):
    """When _mcpgateway_context is absent from scope, falls back to re-authentication."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var

    token = server_id_var.set("default_server_id")

    valid_hex_id = "abc123def456"  # pragma: allowlist secret

    mock_request = MagicMock()
    mock_request.scope = {}  # No _mcpgateway_context
    mock_request.url.path = f"/servers/{valid_hex_id}/mcp"
    mock_request.headers = {"authorization": "Bearer token"}
    mock_request.cookies = {}

    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    raw_jwt = {"sub": "test_user@example.com", "token_use": "api", "teams": ["team-1"]}
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.require_auth_header_first", AsyncMock(return_value=raw_jwt))

    normalized = {"email": "test_user@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True}
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._normalize_jwt_payload", AsyncMock(side_effect=lambda payload: normalized))

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            sid, headers, user = await _get_request_context_or_default()

            assert sid == valid_hex_id
            assert user == normalized
    finally:
        server_id_var.reset(token)


@pytest.mark.asyncio
async def test_should_enforce_streamable_rbac_rejects_truthy_non_bool():
    """_should_enforce_streamable_rbac must only trigger on ``True``, not on truthy values.

    Regression: using ``is True`` identity comparison prevents objects like
    non-empty strings or integers from accidentally enabling RBAC enforcement.
    """
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _should_enforce_streamable_rbac

    # Truthy non-bool values must NOT trigger RBAC
    assert _should_enforce_streamable_rbac({"is_authenticated": 1}) is False
    assert _should_enforce_streamable_rbac({"is_authenticated": "yes"}) is False

    # Only explicit True triggers RBAC
    assert _should_enforce_streamable_rbac({"is_authenticated": True}) is True


@pytest.mark.asyncio
async def test_get_request_context_scope_null_server_id_falls_back(monkeypatch):
    """When _mcpgateway_context has server_id=None, falls back to the ContextVar default."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var

    token = server_id_var.set("default_server_id")

    injected_user_context = {"email": "u@example.com", "teams": [], "is_authenticated": True, "is_admin": False}

    mock_scope = {
        _MCPGATEWAY_CONTEXT_KEY: {
            "server_id": None,  # Null server_id — should fall back to s_id
            "request_headers": {"x-custom": "val"},
            "user_context": injected_user_context,
        }
    }

    mock_request = MagicMock()
    mock_request.scope = mock_scope
    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            sid, headers, user = await _get_request_context_or_default()

            # server_id falls back to s_id ("default_server_id") because gw_ctx value is None
            assert sid == "default_server_id"
            assert headers == {"x-custom": "val"}
            assert user == injected_user_context
    finally:
        server_id_var.reset(token)


@pytest.mark.asyncio
async def test_get_request_context_scope_non_dict_mcpgateway_context_skipped(monkeypatch):
    """When _mcpgateway_context is not a dict, scope path is skipped and falls to re-auth."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var

    token = server_id_var.set("default_server_id")

    mock_request = MagicMock()
    mock_request.scope = {_MCPGATEWAY_CONTEXT_KEY: "not-a-dict"}  # Invalid type
    mock_request.url.path = "/mcp"
    mock_request.headers = {}
    mock_request.cookies = {}

    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport.require_auth_header_first",
        AsyncMock(return_value="anonymous"),
    )

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            sid, _headers, user = await _get_request_context_or_default()

            # Fell through to re-auth fallback → anonymous → empty context
            assert sid == "default_server_id"
            assert user == {}
    finally:
        server_id_var.reset(token)


@pytest.mark.asyncio
async def test_get_request_context_scope_request_none_returns_defaults():
    """When request_context.request is None in the scope-reading step, returns ContextVar defaults."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var, user_context_var

    sid_token = server_id_var.set("default_server_id")
    uc_token = user_context_var.set({})

    mock_ctx = MagicMock()
    mock_ctx.request = None  # No request available

    try:
        with patch.object(type(mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            sid, _headers, user = await _get_request_context_or_default()

            # request is None → scope path skipped → falls to re-auth fallback
            # re-auth fallback also sees request=None → logs warning and returns defaults
            assert sid == "default_server_id"
            assert user == {}
    finally:
        server_id_var.reset(sid_token)
        user_context_var.reset(uc_token)


@pytest.mark.asyncio
async def test_get_request_context_scope_lookup_error_returns_defaults():
    """LookupError in scope-reading step returns ContextVar defaults."""
    # Standard
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var, user_context_var

    sid_token = server_id_var.set("default_server_id")
    uc_token = user_context_var.set({})

    try:
        with patch.object(
            type(mcp_app),
            "request_context",
            new_callable=PropertyMock,
            side_effect=LookupError("no active context"),
        ):
            sid, _headers, user = await _get_request_context_or_default()

            assert sid == "default_server_id"
            assert user == {}
    finally:
        server_id_var.reset(sid_token)
        user_context_var.reset(uc_token)


@pytest.mark.asyncio
async def test_get_request_context_scope_generic_exception_falls_through(monkeypatch, caplog):
    """Generic exception in scope-reading step logs debug and falls through to re-auth."""
    # Standard
    import logging
    from unittest.mock import PropertyMock

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _get_request_context_or_default, mcp_app, server_id_var

    token = server_id_var.set("default_server_id")

    mock_ctx = MagicMock()
    mock_request = MagicMock()
    # First access (scope-reading step) raises generic error
    type(mock_request).scope = PropertyMock(side_effect=RuntimeError("scope broken"))
    mock_ctx.request = mock_request

    # Re-auth fallback: need a fresh mock_ctx that works
    call_count = 0

    def get_request_context():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First call: scope-reading step — request.scope raises
            return mock_ctx
        # Second call: re-auth fallback
        fallback_request = MagicMock()
        fallback_request.url.path = "/mcp"
        fallback_request.headers = {}
        fallback_request.cookies = {}
        fallback_ctx = MagicMock()
        fallback_ctx.request = fallback_request
        return fallback_ctx

    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport.require_auth_header_first",
        AsyncMock(return_value="anonymous"),
    )

    try:
        with patch.object(
            type(mcp_app),
            "request_context",
            new_callable=PropertyMock,
            side_effect=get_request_context,
        ):
            with caplog.at_level(logging.DEBUG, logger="mcpgateway.transports.streamablehttp_transport"):
                sid, _headers, user = await _get_request_context_or_default()

                assert sid == "default_server_id"
                assert user == {}
                assert "Failed to read _mcpgateway_context from scope" in caplog.text
    finally:
        server_id_var.reset(token)


def _scoped_user_context(scoped_permissions):
    """Build an authenticated user context with scoped permissions for testing."""
    return {
        "email": "dev@example.com",
        "teams": ["team-1"],
        "is_admin": False,
        "is_authenticated": True,
        "scoped_permissions": scoped_permissions,
    }


def _patch_request_context(monkeypatch, user_context):
    """Patch _get_request_context_or_default with given user context."""
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(return_value=("server-1", {}, user_context)),
    )


@pytest.mark.asyncio
async def test_list_tools_denied_by_token_scope(monkeypatch):
    """Token without tools.read should be denied list_tools."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_tools

    _patch_request_context(monkeypatch, _scoped_user_context(["servers.use"]))

    with pytest.raises(PermissionError, match="Access denied"):
        await list_tools()


@pytest.mark.asyncio
async def test_list_resources_denied_by_token_scope(monkeypatch):
    """Token without resources.read should be denied list_resources."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resources

    _patch_request_context(monkeypatch, _scoped_user_context(["servers.use"]))

    with pytest.raises(PermissionError, match="Access denied"):
        await list_resources()


@pytest.mark.asyncio
async def test_read_resource_denied_by_token_scope(monkeypatch):
    """Token without resources.read should be denied read_resource."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import read_resource

    _patch_request_context(monkeypatch, _scoped_user_context(["servers.use"]))

    with pytest.raises(PermissionError, match="Access denied"):
        await read_resource("resource://test")


@pytest.mark.asyncio
async def test_list_prompts_denied_by_token_scope(monkeypatch):
    """Token without prompts.read should be denied list_prompts."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_prompts

    _patch_request_context(monkeypatch, _scoped_user_context(["servers.use"]))

    with pytest.raises(PermissionError, match="Access denied"):
        await list_prompts()


@pytest.mark.asyncio
async def test_get_prompt_denied_by_token_scope(monkeypatch):
    """Token without prompts.read should be denied get_prompt."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import get_prompt

    _patch_request_context(monkeypatch, _scoped_user_context(["servers.use"]))

    with pytest.raises(PermissionError, match="Access denied"):
        await get_prompt("test-prompt")


@pytest.mark.asyncio
async def test_list_resource_templates_denied_by_token_scope(monkeypatch):
    """Token without resources.read should be denied list_resource_templates."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import list_resource_templates

    _patch_request_context(monkeypatch, _scoped_user_context(["servers.use"]))

    with pytest.raises(PermissionError, match="Access denied"):
        await list_resource_templates()


@pytest.mark.asyncio
async def test_call_tool_allowed_with_wildcard_scoped_permissions(monkeypatch):
    """Token with wildcard scoped permissions should pass scope check."""
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(
            return_value=(
                "server-1",
                {},
                {"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True, "scoped_permissions": ["*"]},
            )
        ),
    )
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", lambda _headers: None)
    tool_result = MagicMock()
    tool_result.content = [mcp_types.TextContent(type="text", text="ok")]
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=tool_result))

    await call_tool("mytool", {"foo": "bar"})
    tool_service.invoke_tool.assert_called_once()


@pytest.mark.asyncio
async def test_normalize_jwt_payload_with_scoped_permissions(monkeypatch):
    """API token with scopes.permissions should include scoped_permissions in context."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _normalize_jwt_payload
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    auth_cache.get_team_membership_valid_sync.return_value = True
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)

    monkeypatch.setattr("mcpgateway.auth.normalize_token_teams", lambda payload: ["team-a"])

    raw = {
        "sub": "user@example.com",
        "token_use": "api",
        "teams": ["team-a"],
        "scopes": {"permissions": ["tools.read", "servers.use"]},
    }
    result = await _normalize_jwt_payload(raw)
    assert result["scoped_permissions"] == ["tools.read", "servers.use"]
    assert result["is_authenticated"] is True


@pytest.mark.asyncio
async def test_normalize_jwt_payload_uuid_sub_resolves_to_email(monkeypatch):
    """Stateful-session JWT normalization resolves UUID sub before setting email."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _normalize_jwt_payload

    user_id = "11111111-1111-1111-1111-111111111111"
    is_user_admin = MagicMock(return_value=False)

    monkeypatch.setattr("mcpgateway.auth._get_email_by_id_sync", MagicMock(return_value="resolved@example.com"))
    monkeypatch.setattr("mcpgateway.auth.normalize_token_teams", lambda payload: [])

    with patch("mcpgateway.utils.admin_check.is_user_admin", is_user_admin):
        result = await _normalize_jwt_payload({"sub": user_id, "token_use": "api", "teams": []})

    assert result["email"] == "resolved@example.com"
    assert result["is_authenticated"] is True
    is_user_admin.assert_called_once()
    assert is_user_admin.call_args.args[1] == "resolved@example.com"


@pytest.mark.asyncio
async def test_set_logging_level_denied_by_token_scope(monkeypatch):
    """Token without servers.use should be denied set_logging_level."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import set_logging_level

    _patch_request_context(monkeypatch, _scoped_user_context(["tools.read"]))

    with pytest.raises(PermissionError, match="Access denied"):
        await set_logging_level(None, types.SetLevelRequestParams(level="error"))


@pytest.mark.asyncio
async def test_auth_jwt_scoped_permissions_in_user_context(monkeypatch):
    """_auth_jwt should propagate scopes.permissions into user_context_var."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (
        _StreamableHttpAuthHandler,
        user_context_var,
    )

    jwt_payload = {
        "sub": "user@example.com",
        "is_admin": True,
        "token_use": "api",
        "scopes": {"permissions": ["tools.read", "tools.execute", "servers.use"]},
    }

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    # Admin with normalize_token_teams returning None bypasses team membership check
    monkeypatch.setattr("mcpgateway.auth.normalize_token_teams", lambda payload: None)

    handler = _StreamableHttpAuthHandler(
        scope={"type": "http", "headers": []},
        receive=AsyncMock(),
        send=AsyncMock(),
    )

    result = await handler._auth_jwt(token="fake-token")
    assert result is True

    ctx = user_context_var.get()
    assert ctx["scoped_permissions"] == ["tools.read", "tools.execute", "servers.use"]
    assert ctx["email"] == "user@example.com"
    assert ctx["auth_method"] == "jwt"


@pytest.mark.asyncio
async def test_auth_jwt_uuid_sub_uses_signed_user_email_without_uuid_lookup(monkeypatch):
    """UUID-sub API tokens should use signed user.email and avoid UUID DB fallback."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler, user_context_var

    user_id = "11111111-1111-1111-1111-111111111111"
    jwt_payload = {
        "sub": user_id,
        "user": {"email": "owner@example.com", "is_admin": False},
        "is_admin": False,
        "token_use": "api",
        "teams": [],
    }
    user_record = MagicMock()
    user_record.is_active = True
    user_record.is_admin = False

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.require_user_in_db", True)
    monkeypatch.setattr("mcpgateway.auth._get_email_by_id_sync", MagicMock(side_effect=AssertionError("UUID resolver should not be called")))
    get_user_by_email = MagicMock(return_value=user_record)
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", get_user_by_email)
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", MagicMock(return_value=False))
    monkeypatch.setattr("mcpgateway.auth.resolve_trace_team_name", AsyncMock(return_value=None))

    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())

    assert await handler._auth_jwt(token="fake-token") is True
    ctx = user_context_var.get()
    assert ctx["email"] == "owner@example.com"
    get_user_by_email.assert_called_once_with("owner@example.com")


@pytest.mark.asyncio
async def test_auth_jwt_uuid_sub_resolves_to_email_when_metadata_missing(monkeypatch):
    """UUID-sub API tokens without email metadata resolve UUID to email before DB checks."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler, user_context_var

    user_id = "11111111-1111-1111-1111-111111111111"
    jwt_payload = {"sub": user_id, "is_admin": False, "token_use": "api", "teams": []}
    user_record = MagicMock()
    user_record.is_active = True
    user_record.is_admin = False

    get_email_by_id = MagicMock(return_value="resolved@example.com")
    get_user_by_email = MagicMock(return_value=user_record)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.require_user_in_db", True)
    monkeypatch.setattr("mcpgateway.auth._get_email_by_id_sync", get_email_by_id)
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", get_user_by_email)
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", MagicMock(return_value=False))
    monkeypatch.setattr("mcpgateway.auth.resolve_trace_team_name", AsyncMock(return_value=None))

    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())

    assert await handler._auth_jwt(token="fake-token") is True
    assert user_context_var.get()["email"] == "resolved@example.com"
    get_email_by_id.assert_called_once_with(user_id)
    get_user_by_email.assert_called_once_with("resolved@example.com")


@pytest.mark.asyncio
async def test_auth_jwt_unknown_uuid_sub_rejected_when_user_required(monkeypatch):
    """Unknown UUID subjects are rejected in strict DB mode instead of becoming user_email."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler

    user_id = "11111111-1111-1111-1111-111111111111"
    jwt_payload = {"sub": user_id, "is_admin": False, "token_use": "api", "teams": []}
    send_error = AsyncMock(return_value=False)
    get_user_by_email = MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.require_user_in_db", True)
    monkeypatch.setattr("mcpgateway.auth._get_email_by_id_sync", MagicMock(return_value=None))
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", get_user_by_email)
    monkeypatch.setattr(_StreamableHttpAuthHandler, "_send_error", send_error)

    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())

    assert await handler._auth_jwt(token="fake-token") is False
    send_error.assert_awaited_once()
    assert send_error.call_args.kwargs["detail"] == "User not found in database"
    get_user_by_email.assert_not_called()


@pytest.mark.asyncio
async def test_auth_jwt_uses_cached_auth_context_and_cached_teams(monkeypatch):
    """Cached auth context and cached teams should avoid fallback lookups and preserve scoped server ids."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler, user_context_var

    jwt_payload = {
        "sub": "user@example.com",
        "is_admin": False,
        "token_use": "session",
        "scopes": {"server_id": "srv-1"},
    }
    cached_ctx = MagicMock()
    cached_ctx.is_token_revoked = False
    cached_ctx.user = {"is_active": True, "is_admin": True}
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=cached_ctx)
    auth_cache.get_user_teams = AsyncMock(return_value=["team-a"])
    auth_cache.get_team_membership_valid_sync = MagicMock(return_value=True)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", False)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)

    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())

    result = await handler._auth_jwt(token="fake-token")

    assert result is True
    ctx = user_context_var.get()
    assert ctx["teams"] is None  # Admin bypass: effective_is_admin=True overrides cached team list
    assert ctx["permission_is_admin"] is True
    assert ctx["scoped_server_id"] == "srv-1"
    assert ctx["auth_method"] == "jwt"


@pytest.mark.asyncio
async def test_auth_jwt_falls_back_after_cache_errors_and_tolerates_cache_set_failure(monkeypatch):
    """Fallback auth flow should survive cache lookup/set failures and revocation-check exceptions."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler, user_context_var

    jwt_payload = {
        "sub": "user@example.com",
        "is_admin": False,
        "token_use": "session",
    }
    user_record = MagicMock()
    user_record.email = "user@example.com"
    user_record.password_hash = "hash"
    user_record.full_name = "User"
    user_record.is_admin = True
    user_record.is_active = True
    user_record.auth_provider = "local"
    user_record.password_change_required = False
    user_record.email_verified_at = None
    user_record.created_at = None
    user_record.updated_at = None

    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(side_effect=RuntimeError("cache down"))
    auth_cache.set_auth_context = AsyncMock(side_effect=RuntimeError("cache set failed"))
    auth_cache.set_user_teams = AsyncMock(return_value=None)
    auth_cache.get_team_membership_valid_sync = MagicMock(return_value=True)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", False)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", MagicMock(side_effect=RuntimeError("revocation down")))
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", MagicMock(return_value=user_record))
    monkeypatch.setattr("mcpgateway.auth.resolve_session_teams", AsyncMock(return_value=["team-a"]))

    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())

    result = await handler._auth_jwt(token="fake-token")

    assert result is True
    ctx = user_context_var.get()
    assert ctx["teams"] == ["team-a"]
    assert ctx["permission_is_admin"] is True


@pytest.mark.asyncio
async def test_auth_jwt_uses_batched_auth_context_and_caches_team_list(monkeypatch):
    """Batched auth lookups should populate context and tolerate team-cache write failures."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler, user_context_var

    jwt_payload = {
        "sub": "user@example.com",
        "is_admin": False,
        "token_use": "session",
    }
    batched_auth_ctx = {
        "user": {"is_active": True, "is_admin": True},
        "personal_team_id": None,
        "is_token_revoked": False,
        "team_ids": ["team-a"],
    }
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    auth_cache.set_auth_context = AsyncMock(return_value=None)
    auth_cache.set_user_teams = AsyncMock(side_effect=RuntimeError("team cache down"))
    auth_cache.get_team_membership_valid_sync = MagicMock(return_value=True)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", True)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr("mcpgateway.auth._get_auth_context_batched_sync", MagicMock(return_value=batched_auth_ctx))

    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())

    result = await handler._auth_jwt(token="fake-token")

    assert result is True
    ctx = user_context_var.get()
    assert ctx["teams"] is None  # Admin bypass: effective_is_admin=True overrides batched team list
    assert ctx["permission_is_admin"] is True


@pytest.mark.asyncio
async def test_auth_jwt_cached_context_requires_user_when_db_user_missing(monkeypatch):
    """Cached auth contexts without a DB user should reject when REQUIRE_USER_IN_DB is enabled."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler

    jwt_payload = {"sub": "user@example.com", "is_admin": False, "token_use": "session"}
    cached_ctx = MagicMock()
    cached_ctx.is_token_revoked = False
    cached_ctx.user = None
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=cached_ctx)

    send_error = AsyncMock(return_value=False)
    monkeypatch.setattr(_StreamableHttpAuthHandler, "_send_error", send_error)
    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.require_user_in_db", True)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)

    assert await handler._auth_jwt(token="fake-token") is False


@pytest.mark.asyncio
async def test_auth_jwt_returns_invalid_credentials_when_cache_lookup_raises_http_exception(monkeypatch):
    """HTTPException from auth cache lookup should be surfaced as invalid credentials."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler

    jwt_payload = {"sub": "user@example.com", "is_admin": False, "token_use": "session"}
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(side_effect=HTTPException(status_code=401, detail="bad"))

    send_error = AsyncMock(return_value=False)
    monkeypatch.setattr(_StreamableHttpAuthHandler, "_send_error", send_error)
    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", False)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)

    assert await handler._auth_jwt(token="fake-token") is False
    send_error.assert_awaited_once()


@pytest.mark.asyncio
async def test_auth_jwt_batched_context_requires_user_when_db_user_missing(monkeypatch):
    """Batched auth lookups without a DB user should reject when REQUIRE_USER_IN_DB is enabled."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler

    jwt_payload = {"sub": "user@example.com", "is_admin": False, "token_use": "session"}
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)

    send_error = AsyncMock(return_value=False)
    monkeypatch.setattr(_StreamableHttpAuthHandler, "_send_error", send_error)
    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.require_user_in_db", True)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr("mcpgateway.auth._get_auth_context_batched_sync", MagicMock(return_value={"user": None, "team_ids": [], "is_token_revoked": False}))

    assert await handler._auth_jwt(token="fake-token") is False


@pytest.mark.asyncio
async def test_auth_jwt_records_batch_team_cache_hit_on_success(monkeypatch):
    """Successful batched team caching should preserve the resolved team list."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler, user_context_var

    jwt_payload = {"sub": "user@example.com", "is_admin": False, "token_use": "session"}
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    auth_cache.set_auth_context = AsyncMock(return_value=None)
    auth_cache.set_user_teams = AsyncMock(return_value=None)
    auth_cache.get_team_membership_valid_sync = MagicMock(return_value=True)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", True)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr("mcpgateway.auth._get_auth_context_batched_sync", MagicMock(return_value={"user": {"is_active": True, "is_admin": False}, "team_ids": ["team-a"], "is_token_revoked": False}))

    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())
    assert await handler._auth_jwt(token="fake-token") is True
    assert user_context_var.get()["teams"] == ["team-a"]


@pytest.mark.asyncio
async def test_auth_jwt_uses_batched_team_ids_when_auth_cache_is_disabled(monkeypatch):
    """Batched auth lookups should still populate session team context without the cache layer."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler, user_context_var

    jwt_payload = {"sub": "user@example.com", "is_admin": False, "token_use": "session"}
    auth_cache = MagicMock()
    auth_cache.get_team_membership_valid_sync = MagicMock(return_value=True)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", True)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(
        "mcpgateway.auth._get_auth_context_batched_sync",
        MagicMock(return_value={"user": {"is_active": True, "is_admin": False}, "team_ids": ["team-b"], "is_token_revoked": False}),
    )

    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())

    assert await handler._auth_jwt(token="fake-token") is True
    assert user_context_var.get()["teams"] == ["team-b"]


@pytest.mark.asyncio
async def test_auth_jwt_returns_invalid_credentials_when_batched_lookup_raises_http_exception(monkeypatch):
    """HTTPException from the batched auth lookup should be surfaced as invalid credentials."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _StreamableHttpAuthHandler

    jwt_payload = {"sub": "user@example.com", "is_admin": False, "token_use": "session"}
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)

    send_error = AsyncMock(return_value=False)
    monkeypatch.setattr(_StreamableHttpAuthHandler, "_send_error", send_error)
    handler = _StreamableHttpAuthHandler(scope={"type": "http", "headers": []}, receive=AsyncMock(), send=AsyncMock())

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=jwt_payload))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.auth_cache_batch_queries", True)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr("mcpgateway.auth._get_auth_context_batched_sync", MagicMock(side_effect=HTTPException(status_code=401, detail="bad")))

    assert await handler._auth_jwt(token="fake-token") is False
    send_error.assert_awaited_once()


@pytest.mark.asyncio
async def test_complete_denied_by_token_scope(monkeypatch):
    """Token without tools.read should be denied completion/complete."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import complete

    _patch_request_context(monkeypatch, _scoped_user_context(["servers.use"]))

    # Third-Party
    import mcp_types as mcp_types

    ref = mcp_types.PromptReference(type="ref/prompt", name="test-prompt")
    argument = mcp_types.CompleteRequest(
        method="completion/complete",
        params=mcp_types.CompleteRequestParams(ref=ref, argument=mcp_types.CompletionArgument(name="arg", value="val")),
    )

    with pytest.raises(PermissionError, match="Access denied"):
        await complete(ref, argument)


@pytest.mark.asyncio
@pytest.mark.parametrize("server_id", [None, "server-1"])
async def test_complete_denied_by_rbac(monkeypatch, server_id):
    """Reject completion when token scope permits tools.read but RBAC denies it."""
    user_context = _scoped_user_context(["tools.read"])
    monkeypatch.setattr(tr, "_get_request_context_or_default", AsyncMock(return_value=(server_id, None, user_context)))
    permission = AsyncMock(return_value=False)
    monkeypatch.setattr(tr, "_check_streamable_permission", permission)
    completion = AsyncMock()
    monkeypatch.setattr(tr.completion_service, "handle_completion", completion)

    with pytest.raises(PermissionError, match="Access denied"):
        await tr.complete({"type": "ref/prompt", "name": "test"}, {"name": "arg", "value": "val"})

    permission.assert_awaited_once_with(
        user_context=user_context,
        permission="tools.read",
        check_any_team=tr._check_any_team_for_server_scoped_rbac(user_context, server_id),
    )
    completion.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_session_access_skips_rbac_for_unauthenticated(monkeypatch):
    """_validate_streamable_session_access skips RBAC for unauthenticated context.

    Regression: with the is_authenticated value-check fix, contexts with
    is_authenticated=False must cause the function to return (True, 200, "")
    without hitting session-ownership checks.
    """
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

    # Should NOT reach session registry at all
    session_registry = MagicMock()
    session_registry.get_session_owner = AsyncMock(side_effect=AssertionError("should not be called"))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_shared_session_registry", lambda: session_registry)

    allowed, status, detail = await tr._validate_streamable_session_access(
        mcp_session_id="sess-abc",
        user_context={"email": None, "teams": [], "is_authenticated": False, "is_admin": False},
        rpc_method="tools/call",
    )
    assert allowed is True
    assert status == 200


@pytest.mark.asyncio
async def test_call_tool_skips_rbac_for_unauthenticated_context(monkeypatch):
    """call_tool must skip the tools.execute RBAC gate for unauthenticated contexts.

    Regression: _should_enforce_streamable_rbac now correctly returns False
    when is_authenticated is False, so the handler should not attempt
    permission checks at all.
    """
    # Third-Party
    import mcp_types as mcp_types

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._get_request_context_or_default",
        AsyncMock(
            return_value=(
                "server-1",
                {},
                {"email": None, "teams": [], "is_authenticated": False, "is_admin": False},
            )
        ),
    )
    # _check_streamable_permission should NOT be called — if it is, fail the test
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._check_streamable_permission",
        AsyncMock(side_effect=AssertionError("RBAC check should not be reached for unauthenticated")),
    )
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_server_oauth_enforcement", AsyncMock())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.extract_gateway_id_from_headers", lambda _headers: None)

    mock_result = MagicMock()
    mock_result.content = [mcp_types.TextContent(type="text", text="ok")]
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    # Should succeed without hitting the permission check
    result = await call_tool("mytool", {"foo": "bar"})
    assert result is not None


@pytest.mark.asyncio
async def test_session_manager_wrapper_rbac_gate_denies_missing_servers_use(monkeypatch):
    """SessionManagerWrapper RBAC gate returns 403 Access denied when servers.use permission is absent."""
    # Standard
    from contextlib import asynccontextmanager
    import json

    class DummySessionManager:
        def __init__(self):
            self._server_instances = {}

        @asynccontextmanager
        async def run(self):
            yield self

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Session manager must not be reached after RBAC deny")

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._check_streamable_permission",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled",
        False,
    )

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    scope = _make_scope("/servers/123/mcp")
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    token = tr.user_context_var.set({"email": "user@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True})
    try:
        await wrapper.handle_streamable_http(scope, receive, send)
    finally:
        tr.user_context_var.reset(token)
        await wrapper.shutdown()

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 403
    body = json.loads(sent[1]["body"])
    assert body["detail"] == "Access denied"


@pytest.mark.asyncio
async def test_handle_streamable_http_server_not_found_returns_404(monkeypatch):
    """Server-scoped Streamable HTTP requests return 404 when server ID doesn't exist in database."""
    # Standard
    from contextlib import asynccontextmanager

    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper, user_context_var

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Session manager must not be reached when server not found")

    dummy_manager = DummySessionManager()
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: dummy_manager)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)

    # Mock permission check to pass (we want to test the server lookup failure)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))

    # Mock entity_exists to return False (server not found) — uses BaseService.entity_exists
    @asynccontextmanager
    async def mock_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db)

    # First-Party
    from mcpgateway.services.server_service import ServerService

    monkeypatch.setattr(ServerService, "entity_exists", AsyncMock(return_value=False))

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    token = user_context_var.set({"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True})
    try:
        scope = _make_scope("/servers/abc123-def456-789/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1")])
        receive = _make_receive(orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": "1"}))
        send, messages = _make_send_collector()

        await wrapper.handle_streamable_http(scope, receive, send)

        # Verify 404 response
        assert len(messages) >= 2
        assert messages[0]["type"] == "http.response.start"
        assert messages[0]["status"] == 404
        assert messages[1]["type"] == "http.response.body"

        body = orjson.loads(messages[1]["body"])
        assert body["detail"] == "Server not found"
    finally:
        user_context_var.reset(token)


@pytest.mark.asyncio
async def test_handle_streamable_http_server_validation_db_error_returns_503(monkeypatch):
    """Server-scoped Streamable HTTP requests return 503 when database validation fails."""
    # Standard
    from contextlib import asynccontextmanager

    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper, user_context_var

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            raise AssertionError("Session manager must not be reached when DB error occurs")

    dummy_manager = DummySessionManager()
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: dummy_manager)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)

    # Mock permission check to pass (we want to test the DB error handling)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))

    # Mock entity_exists to raise (simulates database failure)
    @asynccontextmanager
    async def mock_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db)

    # First-Party
    from mcpgateway.services.server_service import ServerService

    monkeypatch.setattr(ServerService, "entity_exists", AsyncMock(side_effect=Exception("Database connection failed")))

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    token = user_context_var.set({"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True})
    try:
        scope = _make_scope("/servers/abc123-def456-789/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1")])
        receive = _make_receive(orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": "1"}))
        send, messages = _make_send_collector()

        await wrapper.handle_streamable_http(scope, receive, send)

        # Verify 503 response
        assert len(messages) >= 2
        assert messages[0]["type"] == "http.response.start"
        assert messages[0]["status"] == 503
        assert messages[1]["type"] == "http.response.body"

        body = orjson.loads(messages[1]["body"])
        assert "Service unavailable" in body["detail"]
        assert "unable to verify server" in body["detail"]
    finally:
        user_context_var.reset(token)
        await wrapper.shutdown()


# ---------------------------------------------------------------------------
# Deny-path regression tests for #3891: invalid server IDs must not fall
# through to unscoped global behaviour.
# ---------------------------------------------------------------------------


class TestServerIdDenyPaths:
    """Regression tests ensuring invalid server IDs in /servers/{id}/mcp are
    rejected rather than silently falling through to global (unscoped) access.

    Covers:
    - Non-hex server IDs (e.g. "xyz")
    - URL-encoded special characters (e.g. "hello%20world")
    - Empty server ID segment (/servers//mcp)
    - Path traversal attempts (/../)
    - Hex-format IDs that don't exist in the database
    """

    @pytest.fixture(autouse=True)
    def _patch_infra(self, monkeypatch):
        """Common infrastructure patches for every test in this class."""
        # Standard
        from contextlib import asynccontextmanager

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))

        @asynccontextmanager
        async def mock_get_db():
            yield MagicMock()

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db)

        # entity_exists returns False for every ID (no server exists)
        # First-Party
        from mcpgateway.services.server_service import ServerService

        monkeypatch.setattr(ServerService, "entity_exists", AsyncMock(return_value=False))

        class DummySessionManager:
            @asynccontextmanager
            async def run(self):
                yield self

            async def handle_request(self, scope, receive, send_func):
                raise AssertionError("Session manager must not be reached for invalid server IDs")

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())

    @staticmethod
    async def _run_request(path: str) -> tuple:
        """Fire a request at the given path and return (status, body_dict)."""
        # Third-Party
        import meteorjson as orjson

        # First-Party
        from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper, user_context_var

        wrapper = SessionManagerWrapper()
        await wrapper.initialize()

        token = user_context_var.set({"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True})
        try:
            scope = _make_scope(path, method="POST", headers=[(b"mcp-session-id", b"sess-1")])
            receive = _make_receive(orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": "1"}))
            send_fn, messages = _make_send_collector()

            await wrapper.handle_streamable_http(scope, receive, send_fn)

            assert len(messages) >= 2, f"Expected at least 2 ASGI messages, got {len(messages)}"
            status = messages[0]["status"]
            body = orjson.loads(messages[1]["body"])
            return status, body
        finally:
            user_context_var.reset(token)
            await wrapper.shutdown()

    # --- Non-hex server IDs (primary attack vector from #3891) ---

    @pytest.mark.asyncio
    async def test_non_hex_server_id_xyz_returns_404(self):
        """Non-hex server ID 'xyz' must return 404, not all tools."""
        status, body = await self._run_request("/servers/xyz/mcp")
        assert status == 404
        assert "not found" in body["detail"].lower() or "invalid" in body["detail"].lower()

    @pytest.mark.asyncio
    async def test_non_hex_server_id_with_letters_returns_404(self):
        """Server ID containing non-hex letters (g-z) must return 404."""
        status, body = await self._run_request("/servers/my-server-name/mcp")
        assert status == 404

    @pytest.mark.asyncio
    async def test_url_encoded_special_chars_returns_404(self):
        """URL-encoded special characters in server ID must return 404."""
        status, body = await self._run_request("/servers/hello%20world/mcp")
        assert status == 404

    # --- Empty / malformed server ID ---

    @pytest.mark.asyncio
    async def test_empty_server_id_returns_404(self):
        """Empty server ID segment (/servers//mcp) must return 404."""
        status, body = await self._run_request("/servers//mcp")
        assert status == 404

    # --- Path traversal attempts ---

    @pytest.mark.asyncio
    async def test_path_traversal_returns_404(self):
        """Path traversal in server ID must return 404."""
        status, body = await self._run_request("/servers/../servers/xyz/mcp")
        assert status == 404

    # --- Hex-format IDs that don't exist in DB ---

    @pytest.mark.asyncio
    async def test_hex_nonexistent_server_deadbeef_returns_404(self):
        """Hex-format server ID not in database must return 404."""
        status, body = await self._run_request("/servers/deadbeef/mcp")
        assert status == 404
        assert body["detail"] == "Server not found"

    @pytest.mark.asyncio
    async def test_hex_nonexistent_server_all_zeros_returns_404(self):
        """All-zero UUID-format server ID not in database must return 404."""
        status, body = await self._run_request("/servers/00000000-0000-0000-0000-000000000000/mcp")
        assert status == 404
        assert body["detail"] == "Server not found"

    @pytest.mark.asyncio
    async def test_uppercase_hex_nonexistent_returns_404(self):
        """Uppercase hex server ID not in database must return 404."""
        status, body = await self._run_request("/servers/AABB/mcp")
        assert status == 404
        assert body["detail"] == "Server not found"


@pytest.mark.asyncio
async def test_auth_no_token_sets_anonymous_trace_context(monkeypatch):
    """Permissive MCP auth should label anonymous/public-only trace context."""
    # First-Party
    from mcpgateway.utils.trace_context import clear_trace_context, get_trace_auth_method, get_trace_team_scope, get_trace_user_email

    clear_trace_context()
    monkeypatch.setattr(tr.settings, "mcp_require_auth", False)

    scope = {"path": "/mcp"}
    handler = tr._StreamableHttpAuthHandler(scope, AsyncMock(), AsyncMock())

    allowed = await handler._auth_no_token(path="/mcp", bearer_header_supplied=False)

    assert allowed is True
    assert get_trace_user_email() is None
    assert get_trace_auth_method() == "anonymous"
    assert get_trace_team_scope() == "public"
    clear_trace_context()


@pytest.mark.asyncio
async def test_auth_jwt_sets_trace_context_for_session_token(monkeypatch):
    """JWT MCP auth should populate team-scoped trace context."""
    # First-Party
    from mcpgateway.utils.trace_context import clear_trace_context, get_trace_auth_method, get_trace_team_name, get_trace_team_scope, get_trace_user_email

    clear_trace_context()
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", False)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)
    monkeypatch.setattr(tr.settings, "require_user_in_db", False)

    payload = {
        "sub": "stream@example.com",
        "token_use": "session",
        "user": {"auth_provider": "local"},
    }
    user_record = SimpleNamespace(is_admin=False, is_active=True)

    scope = {"path": "/mcp"}
    handler = tr._StreamableHttpAuthHandler(scope, AsyncMock(), AsyncMock())

    with (
        patch("mcpgateway.transports.streamablehttp_transport.verify_credentials_cached", AsyncMock(return_value=payload)),
        patch("mcpgateway.auth._check_token_revoked_sync", return_value=False),
        patch("mcpgateway.auth._get_user_by_email_sync", return_value=user_record),
        patch("mcpgateway.auth._get_team_name_by_id_sync", return_value="Stream Team"),
        patch("mcpgateway.auth.resolve_session_teams", AsyncMock(return_value=["team-stream"])),
    ):
        allowed = await handler._auth_jwt(token="jwt")

    assert allowed is True
    assert get_trace_user_email() == "stream@example.com"
    assert get_trace_auth_method() == "jwt"
    assert get_trace_team_scope() == "team-stream"
    assert get_trace_team_name() == "Stream Team"
    clear_trace_context()


def test_maybe_open_initialize_span_returns_none_for_non_initialize():
    """Non-initialize JSON-RPC payloads should not create transport spans."""
    body = tr.orjson.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})

    span_cm = tr._maybe_open_initialize_span(body, mcp_session_id=None, server_id=None)

    assert span_cm is None


def test_maybe_open_initialize_span_builds_initialize_attributes(monkeypatch):
    """Initialize payloads should create the public MCP handshake span."""
    captured = {}

    class _SpanContext:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    def _fake_create_span(name, attributes):
        captured["name"] = name
        captured["attributes"] = attributes
        return _SpanContext()

    monkeypatch.setattr(tr, "create_span", _fake_create_span)
    body = tr.orjson.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        }
    )

    span_cm = tr._maybe_open_initialize_span(body, mcp_session_id="session-123", server_id="server-456")

    assert span_cm is not None
    assert captured == {
        "name": "mcp.initialize",
        "attributes": {
            "mcp.protocol_version": "2025-03-26",
            "mcp.session_id": "session-123",
            "server.id": "server-456",
        },
    }


@pytest.mark.asyncio
async def test_handle_streamable_http_initialize_span_closes_cleanly(monkeypatch):
    """The public initialize span should exit cleanly after successful handling."""
    # Standard
    from contextlib import asynccontextmanager

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper, user_context_var

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, _scope, receive, send_func):
            await receive()
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b"{}"})

    @asynccontextmanager
    async def mock_get_db():
        yield MagicMock()

    span_cm = MagicMock()
    span_cm.__enter__ = MagicMock(return_value=MagicMock())
    span_cm.__exit__ = MagicMock(return_value=False)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._maybe_open_initialize_span", lambda *_args, **_kwargs: span_cm)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    token = user_context_var.set({"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True})
    try:
        scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1")])
        receive = _make_receive(
            tr.orjson.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }
            )
        )
        send, _messages = _make_send_collector()

        await wrapper.handle_streamable_http(scope, receive, send)
    finally:
        user_context_var.reset(token)
        await wrapper.shutdown()

    span_cm.__enter__.assert_called_once()
    span_cm.__exit__.assert_called_once()
    assert span_cm.__exit__.call_args.args[-3:] == (None, None, None)


@pytest.mark.asyncio
async def test_handle_streamable_http_initialize_span_exits_with_exception(monkeypatch):
    """The public initialize span should receive the raised exception on exit."""
    # Standard
    from contextlib import asynccontextmanager

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper, user_context_var

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, _scope, receive, _send_func):
            await receive()
            raise ValueError("initialize failed")

    @asynccontextmanager
    async def mock_get_db():
        yield MagicMock()

    span_cm = MagicMock()
    span_cm.__enter__ = MagicMock(return_value=MagicMock())
    span_cm.__exit__ = MagicMock(return_value=False)

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._check_streamable_permission", AsyncMock(return_value=True))
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", mock_get_db)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._maybe_open_initialize_span", lambda *_args, **_kwargs: span_cm)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()

    token = user_context_var.set({"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True})
    try:
        scope = _make_scope("/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-1")])
        receive = _make_receive(
            tr.orjson.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }
            )
        )
        send, _messages = _make_send_collector()

        with pytest.raises(ValueError, match="initialize failed"):
            await wrapper.handle_streamable_http(scope, receive, send)
    finally:
        user_context_var.reset(token)
        await wrapper.shutdown()

    span_cm.__enter__.assert_called_once()
    span_cm.__exit__.assert_called_once()
    exc_type, exc_val, _exc_tb = span_cm.__exit__.call_args.args[-3:]
    assert exc_type is ValueError
    assert isinstance(exc_val, ValueError)
    assert str(exc_val) == "initialize failed"


# --------------------------------------------------------------------------- #
# Security regression tests for _meta handling in direct-proxy (CWE-400/CWE-20)#
# --------------------------------------------------------------------------- #


class TestProxyReadResourceMetaInjection:
    """Tests for _proxy_read_resource_to_gateway meta injection (Finding 7 / CWE-20)."""

    @pytest.mark.asyncio
    async def test_model_dump_uses_by_alias_so_meta_is_not_dropped(self, monkeypatch):
        """_meta must survive the model_dump(by_alias=True)+model_validate round-trip (CWE-20).

        Regression for Finding 7: model_dump() without by_alias=True produces {"uri": ..., "meta": None}
        causing the alias key "_meta" not to be the primary key written. Using by_alias=True ensures
        the output dict has "_meta" as the field key, which is then correctly overwritten with the
        caller-supplied metadata before model_validate is called.
        """
        # Third-Party
        from mcp_types import ReadResourceRequestParams

        meta_data = {"trace_id": "abc", "request_id": "123"}

        # The fixed path: model_dump(by_alias=True) then overwrite _meta
        params = ReadResourceRequestParams(uri="file:///test.txt")
        dump_with_alias = params.model_dump(by_alias=True)

        # With by_alias=True the field appears under its alias "_meta" (not "meta")
        assert "_meta" in dump_with_alias

        # Overwrite with our metadata and validate
        dump_with_alias["_meta"] = meta_data
        validated = ReadResourceRequestParams.model_validate(dump_with_alias)
        assert validated.meta is not None
        # meta is a plain dict in MCP v2 (was RequestMeta model in v1)
        as_dict = validated.meta if isinstance(validated.meta, dict) else validated.meta.model_dump()
        assert meta_data.items() <= as_dict.items()


class TestDirectProxyValidatesMeta:
    """Validate that the direct-proxy branch in read_resource applies CWE-400 guards (Finding 1)."""

    @pytest.mark.asyncio
    async def test_read_resource_direct_proxy_rejects_oversized_meta(self, monkeypatch):
        """meta_data must be validated before _proxy_read_resource_to_gateway is called (Finding 1 / CWE-400)."""
        # First-Party
        from mcpgateway.common.validators import META_MAX_KEYS
        from mcpgateway.transports.streamablehttp_transport import _validate_meta_data

        oversized = {str(i): i for i in range(META_MAX_KEYS + 1)}
        with pytest.raises(ValueError, match="maximum key count"):
            _validate_meta_data(oversized)

    @pytest.mark.asyncio
    async def test_read_resource_direct_proxy_rejects_list_of_dicts_depth_bypass(self, monkeypatch):
        """List-of-dicts depth bypass must be caught before _proxy_read_resource_to_gateway (Finding 1/3 / CWE-400)."""
        # First-Party
        from mcpgateway.transports.streamablehttp_transport import _validate_meta_data

        hidden_depth = {"k": [{"l2": {"l3": "x"}}]}
        with pytest.raises(ValueError, match="maximum nesting depth"):
            _validate_meta_data(hidden_depth)


# ---------------------------------------------------------------------------
# Coverage gap closers for the ADR-052 GET /mcp stream and body-peek helpers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_drain_request_body_translates_end_of_stream_to_disconnected():
    """Lines 2865-2867: ASGI transport errors map to ``disconnected=True`` instead of propagating."""
    # Third-Party
    import anyio  # pylint: disable=import-outside-toplevel

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _drain_request_body  # pylint: disable=import-outside-toplevel

    async def bad_receive():
        raise anyio.EndOfStream()

    result = await _drain_request_body(bad_receive)
    assert result.disconnected is True
    assert result.body is None


@pytest.mark.asyncio
async def test_drain_request_body_translates_closed_resource_error():
    """Lines 2865-2867: ClosedResourceError also maps to a disconnected result."""
    # Third-Party
    import anyio  # pylint: disable=import-outside-toplevel

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _drain_request_body  # pylint: disable=import-outside-toplevel

    async def bad_receive():
        raise anyio.ClosedResourceError()

    result = await _drain_request_body(bad_receive)
    assert result.disconnected is True
    assert result.body is None


@pytest.mark.asyncio
async def test_drain_request_body_translates_os_error():
    """Lines 2865-2867: OSError from the underlying transport becomes a disconnected result."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _drain_request_body  # pylint: disable=import-outside-toplevel

    async def bad_receive():
        raise OSError("socket broken")

    result = await _drain_request_body(bad_receive)
    assert result.disconnected is True
    assert result.body is None


@pytest.mark.asyncio
async def test_maybe_intercept_response_post_invalid_json_falls_through():
    """Lines 2902-2903: malformed JSON body must fall through, not crash."""
    # First-Party
    from mcpgateway.services.notification_service import NotificationService  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.streamablehttp_transport import _maybe_intercept_response_post  # pylint: disable=import-outside-toplevel

    svc = NotificationService()
    receive = _make_chunked_receive(
        {"type": "http.request", "body": b"not json at all", "more_body": False},
    )
    result = await _maybe_intercept_response_post(
        receive=receive,
        mcp_session_id="sess-bad-json",
        notification_service=svc,
    )
    assert result.intercepted is False
    assert result.body == b"not json at all"


@pytest.mark.asyncio
async def test_maybe_intercept_response_post_non_dict_payload_falls_through():
    """Line 2907: top-level array (batch) payload must fall through."""
    # First-Party
    from mcpgateway.services.notification_service import NotificationService  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.streamablehttp_transport import _maybe_intercept_response_post  # pylint: disable=import-outside-toplevel

    svc = NotificationService()
    receive = _make_chunked_receive(
        {"type": "http.request", "body": b'[{"id":"1","result":{}}]', "more_body": False},
    )
    result = await _maybe_intercept_response_post(
        receive=receive,
        mcp_session_id="sess-batch",
        notification_service=svc,
    )
    assert result.intercepted is False


@pytest.mark.asyncio
async def test_maybe_intercept_response_post_missing_result_and_error_falls_through():
    """Line 2911: a dict with ``id`` but no ``result``/``error`` is not a JSON-RPC response."""
    # First-Party
    from mcpgateway.services.notification_service import NotificationService  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.streamablehttp_transport import _maybe_intercept_response_post  # pylint: disable=import-outside-toplevel

    svc = NotificationService()
    # Has `id` but no `result`/`error` and no `method` → falls through via the
    # no-result/no-error guard.
    receive = _make_chunked_receive(
        {"type": "http.request", "body": b'{"jsonrpc":"2.0","id":"1"}', "more_body": False},
    )
    result = await _maybe_intercept_response_post(
        receive=receive,
        mcp_session_id="sess-id-only",
        notification_service=svc,
    )
    assert result.intercepted is False


@pytest.mark.asyncio
async def test_dispatch_peek_outcome_intercepted_emits_202():
    """Lines 3112-3114: ``intercepted=True`` → 202 + HANDLED."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (  # pylint: disable=import-outside-toplevel
        _BodyPeekResult,
        _dispatch_peek_outcome,
        _PeekDispatchOutcome,
    )

    send, messages = _make_send_collector()

    async def dummy_receive():
        return {"type": "http.disconnect"}

    peek = _BodyPeekResult(body=b"{}", intercepted=True)
    outcome, _new_recv = await _dispatch_peek_outcome(
        peek,
        dummy_receive,
        send,
        accepted_body=b"{}",
        log_label="t",
        log_context="sess",
    )
    assert outcome is _PeekDispatchOutcome.HANDLED
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 202


@pytest.mark.asyncio
async def test_dispatch_peek_outcome_disconnected_returns_aborted(caplog):
    """Lines 3118-3119: disconnected result logs and returns ABORTED without touching send."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (  # pylint: disable=import-outside-toplevel
        _BodyPeekResult,
        _dispatch_peek_outcome,
        _PeekDispatchOutcome,
    )

    send, messages = _make_send_collector()

    async def dummy_receive():
        return {"type": "http.disconnect"}

    peek = _BodyPeekResult(body=None, intercepted=False, disconnected=True)
    with caplog.at_level("DEBUG", logger="mcpgateway.transports.streamablehttp_transport"):
        outcome, _new_recv = await _dispatch_peek_outcome(
            peek,
            dummy_receive,
            send,
            accepted_body=b"",
            log_label="notification short-circuit",
            log_context="/mcp",
        )
    assert outcome is _PeekDispatchOutcome.ABORTED
    assert messages == []  # no response was sent
    assert "aborted by client mid-body" in caplog.text


@pytest.mark.asyncio
async def test_dispatch_peek_outcome_too_large_logs_and_falls_through(caplog):
    """Line 3124: too_large result logs debug and falls through with a replay-wrapped receive."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (  # pylint: disable=import-outside-toplevel
        _BodyPeekResult,
        _dispatch_peek_outcome,
        _PeekDispatchOutcome,
    )

    send, _messages = _make_send_collector()

    async def dummy_receive():
        return {"type": "http.disconnect"}

    peek = _BodyPeekResult(
        body=b"prefix",
        intercepted=False,
        too_large=True,
        replay_tail=b"tail",
    )
    with caplog.at_level("DEBUG", logger="mcpgateway.transports.streamablehttp_transport"):
        outcome, new_recv = await _dispatch_peek_outcome(
            peek,
            dummy_receive,
            send,
            accepted_body=b"",
            log_label="response interception",
            log_context="sess-big",
        )
    assert outcome is _PeekDispatchOutcome.FALLTHROUGH
    assert "exceeds peek cap" in caplog.text
    first = await new_recv()
    assert first["body"] == b"prefix"


@pytest.mark.asyncio
async def test_dispatch_peek_outcome_body_none_on_fallthrough_raises_runtime_error(monkeypatch):
    """Line 3126: the invariant guard raises ``RuntimeError`` when body is None on the fall-through path."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import (  # pylint: disable=import-outside-toplevel
        _BodyPeekResult,
        _dispatch_peek_outcome,
    )

    send, _messages = _make_send_collector()

    async def dummy_receive():
        return {"type": "http.disconnect"}

    # Build a valid disconnected result, then mutate it to craft the
    # impossible "body=None on fall-through" shape that the invariant
    # guard must reject.
    peek = _BodyPeekResult(body=None, intercepted=False, disconnected=True)
    object.__setattr__(peek, "disconnected", False)
    with pytest.raises(RuntimeError, match="_BodyPeekResult invariant violation"):
        await _dispatch_peek_outcome(
            peek,
            dummy_receive,
            send,
            accepted_body=b"",
            log_label="t",
            log_context="x",
        )


def test_accepts_event_stream_skips_empty_entries_in_list():
    """Line 3218: empty list entries in Accept header are skipped (trailing/double commas)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _accepts_event_stream  # pylint: disable=import-outside-toplevel

    # Leading/trailing/double commas produce empty entries the parser must skip
    # without tripping on the media_type.partition(";") step.
    assert _accepts_event_stream(",text/event-stream") is True
    assert _accepts_event_stream("text/event-stream,,application/json") is True
    assert _accepts_event_stream(",,,") is False


def test_accepts_event_stream_invalid_q_value_rejects():
    """Lines 3230-3231: malformed q-value treated as 0 (explicit refusal)."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import _accepts_event_stream  # pylint: disable=import-outside-toplevel

    # Non-numeric q value — per spec / defensive choice — treated as q=0 refusal.
    assert _accepts_event_stream("text/event-stream;q=not-a-number") is False
    # But a different media type with a busted q shouldn't save us.
    assert _accepts_event_stream("application/json;q=xyz") is False


@pytest.mark.asyncio
async def test_handle_get_stream_session_affinity_not_initialized_returns_503(monkeypatch, caplog):
    """Lines 3315, 3320-3327: SessionAffinityNotInitializedError → 503."""
    # First-Party
    import mcpgateway.services.session_affinity as sa_mod  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.streamablehttp_transport import _handle_get_stream  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    # Force the "not initialized" condition by clearing the singleton.
    monkeypatch.setattr(sa_mod, "_mcp_session_pool", None, raising=False)

    counter = tr.transport_get_rejected_counter.labels(outcome="bus_unavailable")
    before = counter._value.get()

    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sess-no-affinity"), (b"accept", b"text/event-stream")],
    )
    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        await _handle_get_stream(
            scope=scope,
            receive=_make_receive(b""),
            send=send,
            mcp_session_id="sess-no-affinity",
            last_event_id=None,
            accept="text/event-stream",
        )

    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 503
    headers = dict(starts[0]["headers"])
    assert headers.get(b"retry-after") == b"1"
    assert counter._value.get() == before + 1
    assert "SessionAffinity not initialized" in caplog.text


@pytest.mark.asyncio
async def test_handle_get_stream_claim_unavailable_returns_503(monkeypatch):
    """Lines 3348-3354: ListenerClaimResult.UNAVAILABLE → 503 with retry hint."""
    # First-Party
    from mcpgateway.services.session_affinity import (  # pylint: disable=import-outside-toplevel
        get_session_affinity,
        init_session_affinity,
        ListenerClaimResult,
    )
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.streamablehttp_transport import _handle_get_stream  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)
    affinity = get_session_affinity()
    monkeypatch.setattr(
        affinity,
        "claim_listener",
        AsyncMock(return_value=ListenerClaimResult.UNAVAILABLE),
    )

    counter = tr.transport_get_rejected_counter.labels(outcome="bus_unavailable")
    before = counter._value.get()

    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sess-claim-unavail"), (b"accept", b"text/event-stream")],
    )
    await _handle_get_stream(
        scope=scope,
        receive=_make_receive(b""),
        send=send,
        mcp_session_id="sess-claim-unavail",
        last_event_id=None,
        accept="text/event-stream",
    )
    await reset_server_event_bus()

    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 503
    headers = dict(starts[0]["headers"])
    assert headers.get(b"retry-after") == b"1"
    assert counter._value.get() == before + 1


@pytest.mark.asyncio
async def test_handle_get_stream_unreachable_claim_variant_triggers_assert_never(monkeypatch):
    """Lines 3357-3358: a sentinel ListenerClaimResult the match does not handle trips ``assert_never``."""
    # First-Party
    from mcpgateway.services.session_affinity import (  # pylint: disable=import-outside-toplevel
        get_session_affinity,
        init_session_affinity,
    )
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.streamablehttp_transport import _handle_get_stream  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)
    affinity = get_session_affinity()

    # Return a sentinel that is none of {WON, CONFLICT, UNAVAILABLE}. The
    # defensive ``case _ as _unreachable: assert_never(...)`` should raise.
    monkeypatch.setattr(affinity, "claim_listener", AsyncMock(return_value="bogus-variant"))

    send, _messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sid"), (b"accept", b"text/event-stream")],
    )
    # assert_never raises some form of exception (AssertionError / TypeError
    # depending on implementation); either way the handler must NOT silently
    # fall through to return without emitting a response.
    with pytest.raises(Exception):  # noqa: BLE001
        await _handle_get_stream(
            scope=scope,
            receive=_make_receive(b""),
            send=send,
            mcp_session_id="sid",
            last_event_id=None,
            accept="text/event-stream",
        )
    await reset_server_event_bus()


@pytest.mark.asyncio
async def test_handle_get_stream_event_gen_handles_backlog_overflow(monkeypatch, caplog):
    """Line 3467: ListenerBacklogOverflow in event_gen logs info and exits cleanly."""
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import (  # pylint: disable=import-outside-toplevel
        get_server_event_bus,
        ListenerBacklogOverflow,
        reset_server_event_bus,
    )

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)
    bus = await get_server_event_bus()

    async def overflowing_subscribe(session_id, *, last_event_id=None):  # pylint: disable=unused-argument
        # An async generator that immediately raises ListenerBacklogOverflow on
        # first anext — exercises the dedicated except branch in event_gen.
        if False:
            yield  # pragma: no cover — keep this a valid async generator
        raise ListenerBacklogOverflow(f"queue overflowed for session {session_id}")

    monkeypatch.setattr(bus, "subscribe", overflowing_subscribe)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, _messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sid-overflow"), (b"accept", b"text/event-stream")],
    )

    async def disconnect_quickly():
        await asyncio.sleep(0.1)
        return {"type": "http.disconnect"}

    with caplog.at_level("INFO", logger="mcpgateway.transports.streamablehttp_transport"):
        try:
            await asyncio.wait_for(
                wrapper.handle_streamable_http(scope, disconnect_quickly, send),
                timeout=2.0,
            )
        except asyncio.TimeoutError:
            pass
    await wrapper.shutdown()
    await reset_server_event_bus()
    assert "backlog overflow" in caplog.text


@pytest.mark.asyncio
async def test_handle_get_stream_event_gen_handles_bus_backend_error(monkeypatch, caplog):
    """Line 3472: BusBackendError in event_gen logs a warning and exits cleanly."""
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import (  # pylint: disable=import-outside-toplevel
        BusBackendError,
        get_server_event_bus,
        reset_server_event_bus,
    )

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)
    bus = await get_server_event_bus()

    async def failing_subscribe(session_id, *, last_event_id=None):  # pylint: disable=unused-argument
        if False:
            yield  # pragma: no cover
        raise BusBackendError(f"backend dead for {session_id}")

    monkeypatch.setattr(bus, "subscribe", failing_subscribe)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, _messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sid-backend-err"), (b"accept", b"text/event-stream")],
    )

    async def disconnect_quickly():
        await asyncio.sleep(0.1)
        return {"type": "http.disconnect"}

    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        try:
            await asyncio.wait_for(
                wrapper.handle_streamable_http(scope, disconnect_quickly, send),
                timeout=2.0,
            )
        except asyncio.TimeoutError:
            pass
    await wrapper.shutdown()
    await reset_server_event_bus()
    assert "bus backend error" in caplog.text


@pytest.mark.asyncio
async def test_handle_get_stream_event_gen_logs_unexpected_exception(monkeypatch, caplog):
    """Line 3484: programming-error exceptions in event_gen log a warning with traceback."""
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import (  # pylint: disable=import-outside-toplevel
        get_server_event_bus,
        reset_server_event_bus,
    )

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)
    bus = await get_server_event_bus()

    async def explosive_subscribe(session_id, *, last_event_id=None):  # pylint: disable=unused-argument
        if False:
            yield  # pragma: no cover
        raise ValueError(f"boom for {session_id}")

    monkeypatch.setattr(bus, "subscribe", explosive_subscribe)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, _messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sid-boom"), (b"accept", b"text/event-stream")],
    )

    async def disconnect_quickly():
        await asyncio.sleep(0.1)
        return {"type": "http.disconnect"}

    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        try:
            await asyncio.wait_for(
                wrapper.handle_streamable_http(scope, disconnect_quickly, send),
                timeout=2.0,
            )
        except asyncio.TimeoutError:
            pass
    await wrapper.shutdown()
    await reset_server_event_bus()
    assert "exited unexpectedly" in caplog.text


@pytest.mark.asyncio
async def test_handle_get_stream_stop_async_iteration_ends_stream_cleanly(monkeypatch):
    """Lines 3456-3457: StopAsyncIteration from the bus iterator ends the event generator cleanly."""
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import (  # pylint: disable=import-outside-toplevel
        get_server_event_bus,
        reset_server_event_bus,
    )

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)
    bus = await get_server_event_bus()

    # An async generator that yields zero events and immediately returns —
    # the first anext raises StopAsyncIteration which the event_gen captures
    # and treats as a clean end-of-stream.
    async def empty_subscribe(session_id, *, last_event_id=None):  # pylint: disable=unused-argument
        return
        yield  # pragma: no cover — keeps the function an async generator

    monkeypatch.setattr(bus, "subscribe", empty_subscribe)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sid-empty"), (b"accept", b"text/event-stream")],
    )

    async def disconnect_quickly():
        await asyncio.sleep(0.1)
        return {"type": "http.disconnect"}

    try:
        await asyncio.wait_for(
            wrapper.handle_streamable_http(scope, disconnect_quickly, send),
            timeout=2.0,
        )
    except asyncio.TimeoutError:
        pass
    await wrapper.shutdown()
    await reset_server_event_bus()

    # SSE 200 must have been opened before the empty generator exited.
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 200


@pytest.mark.asyncio
async def test_handle_get_stream_heartbeat_success_resets_failure_counter(monkeypatch):
    """Lines 3408-3409: a successful heartbeat clears ``consecutive_failures``."""
    # First-Party
    from mcpgateway.services.session_affinity import (  # pylint: disable=import-outside-toplevel
        get_session_affinity,
        init_session_affinity,
    )
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)
    affinity = get_session_affinity()

    # Count how many times heartbeat_listener was invoked (to confirm the
    # loop ran at least one successful iteration → reset-branch covered).
    real_hb = affinity.heartbeat_listener
    call_count = {"n": 0}

    async def tracking_hb(session_id, conn_id):
        call_count["n"] += 1
        return await real_hb(session_id, conn_id)

    monkeypatch.setattr(affinity, "heartbeat_listener", tracking_hb)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")
    # Drive the heartbeat to fire inside the test window — TTL of 3 produces
    # a 1s cadence (floored); hold the stream open slightly longer.
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_listener_ttl_seconds", 3)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, _messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sid-hb"), (b"accept", b"text/event-stream")],
    )

    async def disconnect_after_heartbeat():
        await asyncio.sleep(1.3)
        return {"type": "http.disconnect"}

    try:
        await asyncio.wait_for(
            wrapper.handle_streamable_http(scope, disconnect_after_heartbeat, send),
            timeout=3.0,
        )
    except asyncio.TimeoutError:
        pass
    await wrapper.shutdown()
    await reset_server_event_bus()

    assert call_count["n"] >= 1, "heartbeat must have fired at least once to exercise the success branch"


@pytest.mark.asyncio
async def test_handle_get_stream_release_listener_exception_is_logged(monkeypatch, caplog):
    """Lines 3533-3534: release_listener raising during cleanup must be logged, not propagated."""
    # First-Party
    from mcpgateway.services.session_affinity import (  # pylint: disable=import-outside-toplevel
        get_session_affinity,
        init_session_affinity,
    )
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)
    affinity = get_session_affinity()

    async def boom_release(session_id, conn_id):  # pylint: disable=unused-argument
        raise RuntimeError("simulated release failure")

    monkeypatch.setattr(affinity, "release_listener", boom_release)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, _messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sid-release-fail"), (b"accept", b"text/event-stream")],
    )

    async def disconnect_quickly():
        await asyncio.sleep(0.1)
        return {"type": "http.disconnect"}

    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        try:
            await asyncio.wait_for(
                wrapper.handle_streamable_http(scope, disconnect_quickly, send),
                timeout=2.0,
            )
        except asyncio.TimeoutError:
            pass
    await wrapper.shutdown()
    await reset_server_event_bus()
    assert "release_listener raised" in caplog.text


@pytest.mark.asyncio
async def test_handle_get_stream_gauge_dec_exception_is_logged(monkeypatch, caplog):
    """Lines 3542-3543: Prometheus gauge decrement failures during cleanup are logged at debug."""
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)

    # Swap the module-level gauge for a fake whose dec() raises.
    class _BrokenGauge:
        def inc(self):
            return None

        def dec(self):
            raise RuntimeError("prometheus broken")

    monkeypatch.setattr(tr, "transport_get_active_listeners_gauge", _BrokenGauge())

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, _messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sid-gauge"), (b"accept", b"text/event-stream")],
    )

    async def disconnect_quickly():
        await asyncio.sleep(0.1)
        return {"type": "http.disconnect"}

    with caplog.at_level("DEBUG", logger="mcpgateway.transports.streamablehttp_transport"):
        try:
            await asyncio.wait_for(
                wrapper.handle_streamable_http(scope, disconnect_quickly, send),
                timeout=2.0,
            )
        except asyncio.TimeoutError:
            pass
    await wrapper.shutdown()
    await reset_server_event_bus()
    assert "gauge.dec raised" in caplog.text


@pytest.mark.asyncio
async def test_handle_get_stream_heartbeat_task_drain_exception_is_logged(monkeypatch, caplog):
    """Lines 3524-3525: a heartbeat-task failure during cleanup is logged, not propagated."""
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel
    import mcpgateway.transports.streamablehttp_transport as tr_mod  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)

    # Replace ``asyncio.create_task`` just for the heartbeat path so it returns
    # a task that raises a non-CancelledError when awaited. We only intercept
    # tasks whose name starts with "get-stream-heartbeat:" to avoid breaking
    # the sse_starlette internal tasks.
    real_create_task = asyncio.create_task

    class _FailingTask:
        def __init__(self):
            self._cancelled = False

        def cancel(self):
            self._cancelled = True

        def __await__(self):
            async def _raise():
                raise RuntimeError("hb drain fail")

            return _raise().__await__()

    def fake_create_task(coro, *args, name=None, **kwargs):
        if name and name.startswith("get-stream-heartbeat:"):
            # Ensure the real coroutine is still scheduled so the handler runs
            # it (and we close it to avoid "coroutine never awaited" warnings),
            # then return our fake task.
            coro.close()
            return _FailingTask()
        return real_create_task(coro, *args, name=name, **kwargs)

    monkeypatch.setattr(tr_mod.asyncio, "create_task", fake_create_task)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, _messages = _make_send_collector()
    scope = _make_scope(
        "/mcp",
        method="GET",
        headers=[(b"mcp-session-id", b"sid-hb-drain"), (b"accept", b"text/event-stream")],
    )

    async def disconnect_quickly():
        await asyncio.sleep(0.1)
        return {"type": "http.disconnect"}

    with caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
        try:
            await asyncio.wait_for(
                wrapper.handle_streamable_http(scope, disconnect_quickly, send),
                timeout=2.0,
            )
        except asyncio.TimeoutError:
            pass
    await wrapper.shutdown()
    await reset_server_event_bus()
    assert "Heartbeat task drain raised" in caplog.text


@pytest.mark.asyncio
async def test_post_interception_allowed_intercepts_held_responder(monkeypatch):
    """Lines 4270, 4275, 4283-4284: POST interception path when session access passes → HANDLED 202.

    Covers the full happy-path inside the interception block: after
    ``_validate_streamable_session_access`` allows the caller, the peek
    completes and ``_dispatch_peek_outcome`` returns HANDLED (not
    FALLTHROUGH), so the handler must early-return without touching the
    SDK.
    """
    # First-Party
    from mcpgateway.services.notification_service import NotificationService  # pylint: disable=import-outside-toplevel
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    # Force interception path: has_pending_request=True, complete_request returns True.
    fake_svc = MagicMock(spec=NotificationService)
    fake_svc.has_pending_request = MagicMock(return_value=True)
    fake_svc.complete_request = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "mcpgateway.services.notification_service.get_notification_service",
        lambda: fake_svc,
    )
    # Owner check allows the caller.
    monkeypatch.setattr(
        "mcpgateway.transports.streamablehttp_transport._validate_streamable_session_access",
        AsyncMock(return_value=(True, 200, "")),
    )

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    body = b'{"jsonrpc":"2.0","id":"req-x","result":{"content":[]}}'
    scope = _make_scope(
        "/mcp",
        method="POST",
        headers=[(b"mcp-session-id", b"owned-session"), (b"content-type", b"application/json")],
    )
    u_token = user_context_var.set({"email": "owner@example.com", "is_authenticated": True, "is_admin": False, "teams": ["t1"]})
    try:
        await wrapper.handle_streamable_http(scope, _make_receive(body), send)
    finally:
        user_context_var.reset(u_token)
    await wrapper.shutdown()
    await reset_server_event_bus()

    assert not sdk.called, "SDK must be skipped on HANDLED interception"
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 202
    fake_svc.complete_request.assert_awaited_once()


@pytest.mark.asyncio
async def test_post_notification_short_circuit_returns_202(monkeypatch):
    """Line 4319: short-circuit path on a notification POST without session id returns HANDLED 202."""
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity  # pylint: disable=import-outside-toplevel
    from mcpgateway.transports.server_event_bus import reset_server_event_bus  # pylint: disable=import-outside-toplevel

    await reset_server_event_bus()
    init_session_affinity(enable_notifications=False)

    sdk = _CountingSessionManager()
    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_get_stream_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", False)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.cache_type", "memory")

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    send, messages = _make_send_collector()
    # Notification body (no `id`) and no Mcp-Session-Id header → short-circuit path.
    body = b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
    scope = _make_scope(
        "/mcp",
        method="POST",
        headers=[(b"content-type", b"application/json")],
    )
    await wrapper.handle_streamable_http(scope, _make_receive(body), send)
    await wrapper.shutdown()
    await reset_server_event_bus()

    assert not sdk.called, "SDK must not be reached on a short-circuited notification"
    starts = [m for m in messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 202


# ---------------------------------------------------------------------------
# Layer-1 Visibility Filter Tests (Issue #4452)
# Tests for get_scoped_visibility_from_user_context helper and effective admin
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_scoped_visibility_from_user_context_empty_context_returns_public_only():
    """Empty user_context must return (None, []) for public-only access, not admin bypass."""
    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context

    # Test None context
    user_email, token_teams = get_scoped_visibility_from_user_context(None)
    assert user_email is None
    assert token_teams == []  # Public-only, not admin bypass

    # Test empty dict context
    user_email, token_teams = get_scoped_visibility_from_user_context({})
    assert user_email is None
    assert token_teams == []  # Public-only, not admin bypass


@pytest.mark.asyncio
async def test_get_scoped_visibility_from_user_context_admin_bypass():
    """Admin with teams=None gets admin bypass (email, None)."""
    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context

    user_context = {
        "email": "admin@example.com",
        "teams": None,
        "is_admin": True,
    }

    user_email, token_teams = get_scoped_visibility_from_user_context(user_context)
    assert user_email == "admin@example.com"
    assert token_teams is None  # Admin bypass


@pytest.mark.asyncio
async def test_get_scoped_visibility_from_user_context_non_admin_missing_teams():
    """Non-admin with teams=None gets public-only access (secure default)."""
    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context

    user_context = {
        "email": "user@example.com",
        "teams": None,
        "is_admin": False,
    }

    user_email, token_teams = get_scoped_visibility_from_user_context(user_context)
    assert user_email == "user@example.com"
    assert token_teams == []  # Public-only secure default


@pytest.mark.asyncio
async def test_get_scoped_visibility_from_user_context_team_scoped():
    """User with specific teams gets team-scoped access."""
    # First-Party
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context

    user_context = {
        "email": "user@example.com",
        "teams": ["team1", "team2"],
        "is_admin": False,
    }

    user_email, token_teams = get_scoped_visibility_from_user_context(user_context)
    assert user_email == "user@example.com"
    assert token_teams == ["team1", "team2"]


@pytest.mark.asyncio
async def test_streamable_http_auth_sso_platform_admin_gets_admin_bypass(monkeypatch):
    """SSO platform_admin (DB is_admin=True) gets Layer-1 admin bypass via _auth_jwt path.

    Regression test for issue #4070: SSO users with platform_admin RBAC role must get
    admin bypass on StreamableHTTP transport, matching REST API behavior.
    """
    # Standard
    from unittest.mock import MagicMock, patch

    # JWT payload: is_admin=False (SSO user without DB flag)
    async def fake_verify(token):
        return {
            "sub": "sso_admin@example.com",
            "teams": None,  # Unrestricted token
            "user": {"is_admin": False},  # No JWT admin flag
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    # Mock _get_user_by_email_sync to return a user with is_admin=True
    mock_user = MagicMock()
    mock_user.email = "sso_admin@example.com"
    mock_user.is_admin = True
    mock_user.is_active = True

    def mock_get_user(email):
        return mock_user

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer sso-admin-token")])

    async def send(msg):
        pass

    with patch("mcpgateway.auth._get_user_by_email_sync", mock_get_user):
        result = await streamable_http_auth(scope, None, send)

    assert result is True

    # Verify effective admin status was set correctly
    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("email") == "sso_admin@example.com"
    assert user_ctx.get("is_admin") is True  # Effective admin (DB is_admin OR JWT is_admin)
    assert user_ctx.get("permission_is_admin") is True
    # Note: teams=None in JWT gets normalized to [] by normalize_token_teams,
    # but Layer-1 visibility filter will convert (is_admin=True, teams=[]) to admin bypass (None, None)
    assert user_ctx.get("teams") == []


@pytest.mark.asyncio
async def test_streamable_http_auth_basic_auth_admin_gets_admin_bypass(monkeypatch):
    """Basic-auth/dev-mode admin (JWT is_admin=True) gets Layer-1 admin bypass.

    Regression test: basic-auth admins must continue to get admin bypass even when
    not in the database (dev mode scenario).
    """
    # Standard
    from unittest.mock import patch

    # JWT payload: is_admin=True (basic-auth admin)
    async def fake_verify(token):
        return {
            "sub": "dev_admin@example.com",
            "teams": None,
            "user": {"is_admin": True},  # JWT admin flag set
        }

    monkeypatch.setattr(tr, "verify_credentials_cached", fake_verify)

    # Mock _get_user_by_email_sync to return None (user NOT in database)
    def mock_get_user(email):
        return None

    scope = _make_scope("/servers/1/mcp", headers=[(b"authorization", b"Bearer dev-admin-token")])

    async def send(msg):
        pass

    with patch("mcpgateway.auth._get_user_by_email_sync", mock_get_user):
        with patch("mcpgateway.config.settings.require_user_in_db", False):
            result = await streamable_http_auth(scope, None, send)

    assert result is True

    # Verify effective admin status was set correctly
    user_ctx = tr.user_context_var.get()
    assert user_ctx.get("email") == "dev_admin@example.com"
    assert user_ctx.get("is_admin") is True  # Effective admin from JWT
    assert user_ctx.get("permission_is_admin") is True
    # Note: For API tokens (non-session), teams=None in JWT stays as None (not normalized)
    # Layer-1 visibility filter will convert (is_admin=True, teams=None) to admin bypass (None, None)
    assert user_ctx.get("teams") is None


@pytest.mark.asyncio
async def test_normalize_jwt_payload_sso_platform_admin_gets_effective_admin(monkeypatch):
    """_normalize_jwt_payload fallback path: SSO platform_admin gets effective admin status.

    Tests the stateful session fallback path (_normalize_jwt_payload) to ensure
    SSO platform_admins get admin bypass there too, matching the primary _auth_jwt path.
    """
    # Standard
    from unittest.mock import patch

    # Mock is_user_admin to return True (user has platform_admin via RBAC)
    def mock_is_user_admin(db, email):
        return True

    # JWT payload: is_admin=False (SSO user)
    payload = {
        "sub": "sso_admin@example.com",
        "teams": ["team1"],
        "user": {"is_admin": False},
        "token_use": "session",
    }

    with patch("mcpgateway.utils.admin_check.is_user_admin", mock_is_user_admin):
        with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock) as mock_resolve:
            mock_resolve.return_value = ["team1"]

            result = await tr._normalize_jwt_payload(payload)

    # Verify effective admin was computed correctly
    assert result["is_admin"] is True  # Effective admin (DB is_admin OR JWT is_admin)
    assert result["email"] == "sso_admin@example.com"
    assert result["teams"] == ["team1"]


@pytest.mark.asyncio
async def test_normalize_jwt_payload_non_admin_without_db_record():
    """_normalize_jwt_payload: non-admin without DB record gets is_admin=False."""
    # Standard
    from unittest.mock import patch

    # Mock is_user_admin to return False (user NOT in database)
    def mock_is_user_admin(db, email):
        return False

    # JWT payload: is_admin=False, no DB record
    payload = {
        "sub": "regular_user@example.com",
        "teams": ["team1"],
        "user": {"is_admin": False},
        "token_use": "session",
    }

    with patch("mcpgateway.utils.admin_check.is_user_admin", mock_is_user_admin):
        with patch("mcpgateway.auth.resolve_session_teams", new_callable=AsyncMock) as mock_resolve:
            mock_resolve.return_value = ["team1"]

            result = await tr._normalize_jwt_payload(payload)

    # Verify non-admin status
    assert result["is_admin"] is False
    assert result["email"] == "regular_user@example.com"
    assert result["teams"] == ["team1"]


def test_get_scoped_visibility_from_user_context_admin_missing_teams_key():
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context

    user_email, token_teams = get_scoped_visibility_from_user_context({"email": "admin@x.com", "is_admin": True})

    assert user_email == "admin@x.com"
    assert token_teams == []


def test_get_scoped_visibility_from_user_context_admin_with_empty_teams():
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context

    user_email, token_teams = get_scoped_visibility_from_user_context({"email": "admin@x.com", "is_admin": True, "teams": []})

    assert user_email == "admin@x.com"
    assert token_teams == []


def test_get_scoped_visibility_from_user_context_admin_with_team_scope():
    from mcpgateway.auth_context import get_scoped_visibility_from_user_context

    user_email, token_teams = get_scoped_visibility_from_user_context({"email": "admin@x.com", "is_admin": True, "teams": ["team1"]})

    assert user_email == "admin@x.com"
    assert token_teams == ["team1"]


@pytest.mark.asyncio
async def test_list_tools_sso_admin_gets_admin_bypass_at_service_layer(monkeypatch):
    user_context = {"email": "sso_admin@example.com", "is_admin": True, "teams": []}
    monkeypatch.setattr(tr, "_get_request_context_or_default", AsyncMock(return_value=(None, {}, user_context)))

    called = {}

    def fake_get_scoped_visibility(_ctx):
        return None, None

    async def fake_list_tools(db, include_inactive, limit, user_email, token_teams, _request_headers):
        called["args"] = (user_email, token_teams)
        return [], 0

    monkeypatch.setattr("mcpgateway.auth_context.get_scoped_visibility_from_user_context", fake_get_scoped_visibility)
    monkeypatch.setattr(tr.tool_service, "list_tools", fake_list_tools)

    @asynccontextmanager
    async def dummy_db():
        yield object()

    monkeypatch.setattr(tr, "get_db", dummy_db)

    await list_tools()

    assert called["args"] == (None, None)


# ---------------------------------------------------------------------------
# v2 handler adapter tests (_adapt_* wrappers)
# ---------------------------------------------------------------------------
class TestV2HandlerAdapters:
    """Cover the v2 (ctx, params) -> v1 handler adapter wrappers."""

    @pytest.mark.asyncio
    async def test_adapt_list_tools_sets_ctx_and_wraps(self, monkeypatch):
        sentinel_ctx = object()
        tool = types.Tool(name="t", inputSchema={"type": "object"})
        seen = {}

        async def fake_list_tools(method, params):
            seen["ctx"] = tr._v2_request_ctx.get()
            return {"tools": [tool]}

        monkeypatch.setattr(tr, "_list_catalog_page", fake_list_tools)
        result = await tr._adapt_list_tools(sentinel_ctx)

        assert isinstance(result, types.ListToolsResult)
        assert result.tools == [tool]
        assert seen["ctx"] is sentinel_ctx
        assert tr._v2_request_ctx.get() is None

    @pytest.mark.asyncio
    async def test_adapt_call_tool_passthrough_result(self, monkeypatch):
        expected = types.CallToolResult(content=[types.TextContent(type="text", text="ok")])

        async def fake_call_tool(name, arguments):
            assert name == "tool1"
            assert arguments == {"a": 1}
            return expected

        monkeypatch.setattr(tr, "call_tool", fake_call_tool)
        result = await tr._adapt_call_tool(object(), SimpleNamespace(name="tool1", arguments={"a": 1}))

        assert result is expected

    @pytest.mark.asyncio
    async def test_adapt_call_tool_tuple_shape(self, monkeypatch):
        content = [types.TextContent(type="text", text="ok")]

        async def fake_call_tool(name, arguments):
            return (content, {"k": 1})

        monkeypatch.setattr(tr, "call_tool", fake_call_tool)
        result = await tr._adapt_call_tool(object(), SimpleNamespace(name="tool1", arguments=None))

        assert isinstance(result, types.CallToolResult)
        assert list(result.content) == content
        assert result.structured_content == {"k": 1}

    @pytest.mark.asyncio
    async def test_adapt_call_tool_list_and_scalar_shapes(self, monkeypatch):
        content = [types.TextContent(type="text", text="ok")]

        async def fake_list_result(name, arguments):
            return content

        monkeypatch.setattr(tr, "call_tool", fake_list_result)
        result = await tr._adapt_call_tool(object(), SimpleNamespace(name="tool1", arguments={}))
        assert list(result.content) == content

        async def fake_scalar_result(name, arguments):
            return None

        monkeypatch.setattr(tr, "call_tool", fake_scalar_result)
        result = await tr._adapt_call_tool(object(), SimpleNamespace(name="tool1", arguments={}))
        assert list(result.content) == []

    @pytest.mark.asyncio
    async def test_adapt_list_prompts_wraps(self, monkeypatch):
        prompt = types.Prompt(name="p")

        async def fake_list_prompts(method, params):
            return {"prompts": [prompt]}

        monkeypatch.setattr(tr, "_list_catalog_page", fake_list_prompts)
        result = await tr._adapt_list_prompts(object())

        assert isinstance(result, types.ListPromptsResult)
        assert result.prompts == [prompt]

    @pytest.mark.asyncio
    async def test_adapt_get_prompt_passthrough(self, monkeypatch):
        expected = types.GetPromptResult(messages=[])

        async def fake_get_prompt(name, arguments):
            assert name == "p1"
            return expected

        monkeypatch.setattr(tr, "get_prompt", fake_get_prompt)
        result = await tr._adapt_get_prompt(object(), SimpleNamespace(name="p1", arguments={}))

        assert result is expected

    @pytest.mark.asyncio
    async def test_adapt_list_resources_wraps(self, monkeypatch):
        resource = types.Resource(uri="file:///x", name="x")

        async def fake_list_resources(method, params):
            return {"resources": [resource]}

        monkeypatch.setattr(tr, "_list_catalog_page", fake_list_resources)
        result = await tr._adapt_list_resources(object())

        assert isinstance(result, types.ListResourcesResult)
        assert result.resources == [resource]

    @pytest.mark.asyncio
    async def test_adapt_read_resource_list_passthrough(self, monkeypatch):
        contents = [types.TextResourceContents(uri="file:///x", text="rich", mime_type="text/plain", meta={"ui": {}})]

        async def fake_read_resource(uri):
            return contents

        monkeypatch.setattr(tr, "read_resource", fake_read_resource)
        result = await tr._adapt_read_resource(object(), SimpleNamespace(uri="file:///x"))

        assert isinstance(result, types.ReadResourceResult)
        assert result.contents == contents

    @pytest.mark.asyncio
    async def test_adapt_read_resource_bytes_branch(self, monkeypatch):
        async def fake_read_resource(uri):
            return b"bin"

        monkeypatch.setattr(tr, "read_resource", fake_read_resource)
        result = await tr._adapt_read_resource(object(), SimpleNamespace(uri="file:///x"))

        assert isinstance(result.contents[0], types.BlobResourceContents)
        # Standard
        import base64  # pylint: disable=import-outside-toplevel

        assert base64.b64decode(result.contents[0].blob) == b"bin"

    @pytest.mark.asyncio
    async def test_adapt_read_resource_str_branch(self, monkeypatch):
        async def fake_read_resource(uri):
            return "txt"

        monkeypatch.setattr(tr, "read_resource", fake_read_resource)
        result = await tr._adapt_read_resource(object(), SimpleNamespace(uri="file:///x"))

        assert isinstance(result.contents[0], types.TextResourceContents)
        assert result.contents[0].text == "txt"

    @pytest.mark.asyncio
    async def test_adapt_list_resource_templates_dict_coercion(self, monkeypatch):
        async def fake_list_resource_templates(method, params):
            return {"resourceTemplates": [{"uriTemplate": "x://{id}", "name": "t"}]}

        monkeypatch.setattr(tr, "_list_catalog_page", fake_list_resource_templates)
        result = await tr._adapt_list_resource_templates(object())

        assert isinstance(result, types.ListResourceTemplatesResult)
        assert result.resource_templates[0].name == "t"

    @pytest.mark.asyncio
    async def test_adapt_complete_delegates(self, monkeypatch):
        expected = types.CompleteResult(completion=types.Completion(values=["a"], total=1, hasMore=False))

        async def fake_complete(ref, argument, context, meta):
            assert context is None
            assert meta == {"trace": "completion-1"}
            return expected

        monkeypatch.setattr(tr, "complete", fake_complete)
        result = await tr._adapt_complete(
            object(),
            SimpleNamespace(ref={"type": "ref/prompt", "name": "p"}, argument={"name": "a", "value": ""}, meta={"trace": "completion-1"}),
        )

        assert result is expected


class TestDualEra:
    """Era-aware routing of the session/session-less peeks in the streamable ingress."""

    @pytest.mark.asyncio
    async def test_modern_era_request_bypasses_unknown_method_peek(self, monkeypatch):
        """A modern MCP-Protocol-Version header sends the request to the SDK untouched."""
        sdk = _CountingSessionManager()
        monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

        wrapper = SessionManagerWrapper()
        await wrapper.initialize()
        send, messages = _make_send_collector()
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}}).encode()

        scope = _make_scope("/mcp", headers=[(b"mcp-protocol-version", b"2026-07-28")])
        await wrapper.handle_streamable_http(scope, _make_receive(body), send)
        await wrapper.shutdown()

        assert sdk.called  # the SDK's modern classifier owns the request end-to-end
        response_body = next(m for m in messages if m["type"] == "http.response.body")
        assert response_body["body"] == b"ok"  # the SDK double answered, not the -32601 peek

    @pytest.mark.asyncio
    async def test_handshake_version_header_is_still_peeked(self, monkeypatch):
        """A handshake-era(legacy) header does NOT bypass the peek."""
        sdk = _CountingSessionManager()
        monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: sdk)
        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)

        wrapper = SessionManagerWrapper()
        await wrapper.initialize()
        send, messages = _make_send_collector()
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "definitely/not/a/real/method", "params": {}}).encode()

        scope = _make_scope("/mcp", headers=[(b"mcp-protocol-version", b"2025-11-25")])
        await wrapper.handle_streamable_http(scope, _make_receive(body), send)
        await wrapper.shutdown()

        assert not sdk.called
        response_body = next(m for m in messages if m["type"] == "http.response.body")
        payload = json.loads(response_body["body"])
        assert payload["error"]["code"] == -32601
        assert payload["id"] == 7

    def test_server_discover_is_a_known_mcp_request_method(self):
        """`server/discover` must never again be classified as an unknown method."""
        assert tr._is_known_mcp_request_method("server/discover")


_PROGRESS_TOOL = "slow"
_PROGRESS_BODY = orjson.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": _PROGRESS_TOOL,
            "arguments": {},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {},
                "progressToken": "tok-1",
            },
        },
    }
)
_PROGRESS_HEADERS = [
    (b"mcp-protocol-version", b"2026-07-28"),
    (b"mcp-method", b"tools/call"),
    (b"mcp-name", _PROGRESS_TOOL.encode()),
    (b"accept", b"application/json, text/event-stream"),
    (b"content-type", b"application/json"),
]


class _RecordingSessionManager:
    """Session manager double that records each body the SDK would read."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.bodies: list[bytes] = []

    @asynccontextmanager
    async def run(self):
        yield self

    async def handle_request(self, scope, receive, send_func):
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        self.bodies.append(body)
        await send_func({"type": "http.response.start", "status": 200, "headers": []})
        await send_func({"type": "http.response.body", "body": b"ok"})


def _body_then_disconnect_on(body: bytes, hang_up):
    """Yield ``body`` once, then report ``http.disconnect`` only after ``hang_up`` is set, like a live ASGI server."""
    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await hang_up.wait()
        return {"type": "http.disconnect"}

    return receive


def _sse_frames(messages) -> list[dict]:
    """Decode the JSON payload of every SSE ``data:`` line the gateway sent."""
    stream = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body").decode()
    return [json.loads(line[len("data:") :]) for line in stream.splitlines() if line.startswith("data:") and line[len("data:") :].strip()]


class TestProgressStreamRouting:
    """JSON mode answers modern requests that carry a progress token on the SSE manager (#6647)."""

    @staticmethod
    async def _route(monkeypatch, body, headers, *, json_mode=True, receive=None):
        """Send one POST /mcp through a wrapper whose managers are recording doubles."""
        monkeypatch.setattr(tr.settings, "json_response_enabled", json_mode)
        monkeypatch.setattr(tr.settings, "use_stateful_sessions", False)
        monkeypatch.setattr(tr, "StreamableHTTPSessionManager", _RecordingSessionManager)
        wrapper = SessionManagerWrapper()
        await wrapper.initialize()
        send, _messages = _make_send_collector()
        try:
            await wrapper.handle_streamable_http(_make_scope("/mcp", headers=headers), receive or _make_receive(body), send)
        finally:
            await wrapper.shutdown()
        return wrapper

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            pytest.param(b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"_meta":{"progressToken":"a"}}}', True, id="string_token"),
            pytest.param(b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"_meta":{"progressToken":5}}}', True, id="int_token"),
            pytest.param(b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"_meta":{"progressToken":true}}}', False, id="bool_token"),
            pytest.param(b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"progressToken":"a"}}', False, id="no_meta"),
            pytest.param(b'[{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"_meta":{"progressToken":"a"}}}]', False, id="array"),
            pytest.param(b'{"progressToken": ', False, id="invalid_json"),
            pytest.param(None, False, id="none"),
        ],
    )
    def test_requests_progress_stream(self, body, expected):
        assert tr._requests_progress_stream(body) is expected

    @pytest.mark.asyncio
    async def test_modern_progress_request_uses_sse_manager(self, monkeypatch):
        wrapper = await self._route(monkeypatch, _PROGRESS_BODY, _PROGRESS_HEADERS)

        assert wrapper.progress_session_manager.kwargs == {"app": tr.mcp_app, "event_store": None, "json_response": False, "stateless": True}
        assert wrapper.progress_session_manager.bodies == [_PROGRESS_BODY]
        assert wrapper.session_manager.bodies == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("headers", "body", "json_mode", "peek_cap"),
        [
            pytest.param([(b"mcp-protocol-version", b"2025-11-25"), (b"accept", b"application/json, text/event-stream")], _PROGRESS_BODY, True, None, id="legacy_header"),
            pytest.param([(b"mcp-protocol-version", b"2026-07-28"), (b"accept", b"application/json")], _PROGRESS_BODY, True, None, id="json_only_accept"),
            pytest.param(_PROGRESS_HEADERS, _PROGRESS_BODY.replace(b'"progressToken":"tok-1"', b'"other":"x"'), True, None, id="no_token"),
            pytest.param(_PROGRESS_HEADERS, _PROGRESS_BODY, True, 16, id="body_over_peek_cap"),
            pytest.param(_PROGRESS_HEADERS, _PROGRESS_BODY, False, None, id="json_mode_off"),
        ],
    )
    async def test_progress_routing_falls_back(self, monkeypatch, headers, body, json_mode, peek_cap):
        if peek_cap is not None:
            monkeypatch.setattr(tr.settings, "mcp_body_peek_max_bytes", peek_cap)
        wrapper = await self._route(monkeypatch, body, headers, json_mode=json_mode)

        assert wrapper.session_manager.bodies == [body]
        if json_mode:
            assert wrapper.progress_session_manager.bodies == []
        else:
            assert wrapper.progress_session_manager is None

    @pytest.mark.asyncio
    async def test_progress_routing_stops_when_client_disconnects_during_drain(self, monkeypatch):
        wrapper = await self._route(monkeypatch, _PROGRESS_BODY, _PROGRESS_HEADERS, receive=_make_receive_disconnect())

        assert wrapper.session_manager.bodies == []
        assert wrapper.progress_session_manager.bodies == []

    @pytest.mark.asyncio
    async def test_progress_routing_skips_repeated_version_header(self, monkeypatch):
        headers = [(b"mcp-protocol-version", b"2025-11-25"), (b"mcp-protocol-version", b"2026-07-28"), (b"accept", b"application/json, text/event-stream")]
        wrapper = await self._route(monkeypatch, _PROGRESS_BODY, headers)

        assert wrapper.session_manager.bodies == [_PROGRESS_BODY]
        assert wrapper.progress_session_manager.bodies == []

    @staticmethod
    def _serve_progress_tool(monkeypatch, invoke):
        """Run the real gateway wrapper in JSON mode with ``invoke`` behind tools/call."""

        @asynccontextmanager
        async def fake_get_db():
            yield MagicMock()

        monkeypatch.setattr(tr.settings, "json_response_enabled", True)
        monkeypatch.setattr(tr.settings, "use_stateful_sessions", False)
        monkeypatch.setattr(tr, "get_db", fake_get_db)
        # Earlier tests in this module leave a LookupError-raising request_context; restore the v2 shim.
        monkeypatch.setattr(type(tr.mcp_app), "request_context", property(lambda _self: tr._get_v2_ctx()))
        monkeypatch.setattr(tr, "_get_request_context_or_default", AsyncMock(return_value=(None, {}, {})))
        monkeypatch.setattr(tr, "_list_catalog_page", AsyncMock(return_value={"tools": [{"name": _PROGRESS_TOOL, "inputSchema": {"type": "object"}}]}))
        monkeypatch.setattr(tool_service, "invoke_tool", invoke)

    @pytest.mark.asyncio
    async def test_progress_frames_through_gateway(self, monkeypatch):
        async def invoke(**kwargs):
            await kwargs["progress_callback"](1, 2, "a")
            await kwargs["progress_callback"](2, 2, "b")
            return types.CallToolResult(content=[types.TextContent(type="text", text="done")], is_error=False)

        self._serve_progress_tool(monkeypatch, invoke)
        wrapper = SessionManagerWrapper()
        await wrapper.initialize()
        send, messages = _make_send_collector()
        try:
            await wrapper.handle_streamable_http(_make_scope("/mcp", headers=_PROGRESS_HEADERS), _body_then_disconnect_on(_PROGRESS_BODY, asyncio.Event()), send)
        finally:
            await wrapper.shutdown()

        start = next(m for m in messages if m["type"] == "http.response.start")
        assert dict(start["headers"])[b"content-type"].startswith(b"text/event-stream")
        frames = _sse_frames(messages)
        progress = [f for f in frames if f.get("method") == "notifications/progress"]
        assert [(p["params"]["progressToken"], p["params"]["progress"], p["params"]["message"]) for p in progress] == [("tok-1", 1, "a"), ("tok-1", 2, "b")]
        assert frames[-1]["id"] == 1
        assert frames[-1]["result"]["content"][0]["text"] == "done"

    @pytest.mark.asyncio
    async def test_spawned_progress_frames_all_arrive_before_result(self, monkeypatch):
        """Progress callbacks spawned as tasks, as the SDK client does, all reach the client before the result."""
        count = 50

        async def invoke(**kwargs):
            loop = asyncio.get_running_loop()
            for i in range(1, count + 1):
                loop.create_task(kwargs["progress_callback"](i, count, f"step {i}"))
            return types.CallToolResult(content=[types.TextContent(type="text", text="done")], is_error=False)

        self._serve_progress_tool(monkeypatch, invoke)
        wrapper = SessionManagerWrapper()
        await wrapper.initialize()
        send, messages = _make_send_collector()
        try:
            await wrapper.handle_streamable_http(_make_scope("/mcp", headers=_PROGRESS_HEADERS), _body_then_disconnect_on(_PROGRESS_BODY, asyncio.Event()), send)
        finally:
            await wrapper.shutdown()

        frames = _sse_frames(messages)
        progress = [f["params"]["progress"] for f in frames if f.get("method") == "notifications/progress"]
        assert progress == list(range(1, count + 1))
        assert frames[-1]["id"] == 1
        assert frames[-1]["result"]["content"][0]["text"] == "done"

    @pytest.mark.asyncio
    async def test_progress_frames_survive_upstream_client_teardown(self, monkeypatch):
        """Progress sends blocked when the upstream client cancels its task group still reach the client before the result."""
        count = 50

        async def invoke(**kwargs):
            async with anyio.create_task_group() as upstream:
                for i in range(1, count + 1):
                    upstream.start_soon(kwargs["progress_callback"], i, count, f"step {i}")
                await anyio.sleep(0)
                result = types.CallToolResult(content=[types.TextContent(type="text", text="done")], is_error=False)
                upstream.cancel_scope.cancel()
            return result

        self._serve_progress_tool(monkeypatch, invoke)
        wrapper = SessionManagerWrapper()
        await wrapper.initialize()
        send, messages = _make_send_collector()
        try:
            await wrapper.handle_streamable_http(_make_scope("/mcp", headers=_PROGRESS_HEADERS), _body_then_disconnect_on(_PROGRESS_BODY, asyncio.Event()), send)
        finally:
            await wrapper.shutdown()

        frames = _sse_frames(messages)
        progress = [f["params"]["progress"] for f in frames if f.get("method") == "notifications/progress"]
        assert progress == list(range(1, count + 1))
        assert frames[-1]["id"] == 1
        assert frames[-1]["result"]["content"][0]["text"] == "done"

    @pytest.mark.asyncio
    async def test_progress_sse_hangup_cancels_handler(self, monkeypatch):
        cancelled = asyncio.Event()
        progress_sent = asyncio.Event()

        async def invoke(**kwargs):
            await kwargs["progress_callback"](1, 2, "a")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        self._serve_progress_tool(monkeypatch, invoke)
        messages: list[dict] = []

        async def send(message):
            messages.append(message)
            if b"notifications/progress" in message.get("body", b""):
                progress_sent.set()

        wrapper = SessionManagerWrapper()
        await wrapper.initialize()
        try:
            async with asyncio.timeout(5):
                await wrapper.handle_streamable_http(_make_scope("/mcp", headers=_PROGRESS_HEADERS), _body_then_disconnect_on(_PROGRESS_BODY, progress_sent), send)
        finally:
            await wrapper.shutdown()

        assert cancelled.is_set()
        assert [f.get("method") for f in _sse_frames(messages)] == ["notifications/progress"]

    @pytest.mark.asyncio
    async def test_progress_switch_requires_auth(self, monkeypatch):
        """Unauthenticated (401) and server-denied (403) progress requests never reach the SSE manager."""
        # First-Party
        from mcpgateway.main import MCPPathRewriteMiddleware

        monkeypatch.setattr(tr.settings, "json_response_enabled", True)
        monkeypatch.setattr(tr.settings, "use_stateful_sessions", False)
        monkeypatch.setattr(tr.settings, "mcpgateway_session_affinity_enabled", False)
        monkeypatch.setattr(tr, "StreamableHTTPSessionManager", _RecordingSessionManager)
        wrapper = SessionManagerWrapper()
        await wrapper.initialize()
        try:
            monkeypatch.setattr(tr.settings, "mcp_require_auth", True)
            send, messages = _make_send_collector()
            scope = _make_scope("/mcp", headers=_PROGRESS_HEADERS)
            scope["path"] = "/mcp"
            await MCPPathRewriteMiddleware(wrapper.handle_streamable_http)(scope, _make_receive(_PROGRESS_BODY), send)
            assert messages[0]["status"] == tr.HTTP_401_UNAUTHORIZED

            token = user_context_var.set({"email": "dev@example.com", "teams": ["team-1"], "is_admin": False, "is_authenticated": True})
            try:
                monkeypatch.setattr(tr, "_check_streamable_permission", AsyncMock(return_value=False))
                send, messages = _make_send_collector()
                await wrapper.handle_streamable_http(_make_scope("/servers/abc-123-def/mcp", headers=_PROGRESS_HEADERS), _make_receive(_PROGRESS_BODY), send)
                assert messages[0]["status"] == tr.HTTP_403_FORBIDDEN
            finally:
                user_context_var.reset(token)
        finally:
            await wrapper.shutdown()

        assert wrapper.progress_session_manager.bodies == []
        assert wrapper.session_manager.bodies == []


_X_MCP_HEADER_SCHEMA = {"type": "object", "properties": {"region": {"type": "string", "x-mcp-header": "Region"}}}


class TestXMcpHeaderServing:
    """The gateway as a server enforces x-mcp-header annotations on modern tools/call requests."""

    @staticmethod
    def _serve_annotated_tool(monkeypatch) -> AsyncMock:
        """Publish one annotated tool through the gateway's catalog and return the patched invoke_tool."""
        tool = MagicMock()
        tool.name = "routed"
        tool.title = None
        tool.description = "routes by region"
        tool.input_schema = _X_MCP_HEADER_SCHEMA
        tool.output_schema = None
        tool.annotations = {}

        @asynccontextmanager
        async def fake_get_db():
            yield MagicMock()

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
        # mcp 2.2 attaches the HTTP request to the handler context, so the catalog handlers would
        # authenticate it; supply the default (no server, no headers, anonymous) context instead.
        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_request_context_or_default", AsyncMock(return_value=(None, {}, {})))
        monkeypatch.setattr(
            tr,
            "_list_catalog_page",
            AsyncMock(return_value={"tools": [{"name": tool.name, "description": tool.description, "inputSchema": tool.input_schema}]}),
        )
        invoke = AsyncMock(return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")], is_error=False))
        monkeypatch.setattr(tool_service, "invoke_tool", invoke)
        return invoke

    @staticmethod
    @asynccontextmanager
    async def _modern_client(extra_headers: dict[str, str]):
        """A 2026-07-28 SDK client talking in-process to the session manager the gateway wraps."""
        manager = tr.StreamableHTTPSessionManager(app=tr.mcp_app, stateless=True, json_response=True)
        token = server_id_var.set(None)
        try:
            async with manager.run():
                async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=manager.handle_request), base_url="http://gateway", headers=extra_headers) as http:
                    async with Client(streamable_http_client("http://gateway/mcp", http_client=http), mode="2026-07-28") as client:
                        yield client
        finally:
            server_id_var.reset(token)

    @pytest.mark.asyncio
    async def test_mcp_param_header_disagreeing_with_the_body_is_rejected_before_dispatch(self, monkeypatch):
        # mcp 2.3.0: Client.call_tool() transparently retries on HEADER_MISMATCH after a tools/list.
        # Use client.session.call_tool() (ClientSession) which has no retry logic, so the server
        # rejection surfaces directly as MCPError.
        invoke = self._serve_annotated_tool(monkeypatch)
        async with self._modern_client({"Mcp-Param-Region": "us"}) as client:
            with pytest.raises(MCPError) as mismatch:
                await client.session.call_tool("routed", {"region": "eu"})
            with pytest.raises(MCPError) as absent:
                await client.session.call_tool("routed", {})
        assert mismatch.value.error.code == -32020
        assert mismatch.value.error.message == "Mcp-Param-Region header does not match the request body's 'region' argument"
        assert absent.value.error.code == -32020
        assert absent.value.error.message == "Mcp-Param-Region header is present but the request body's 'region' argument is absent"
        invoke.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_client_that_listed_the_tool_mirrors_the_header_and_reaches_it(self, monkeypatch):
        invoke = self._serve_annotated_tool(monkeypatch)
        async with self._modern_client({}) as client:
            await client.list_tools()
            result = await client.call_tool("routed", {"region": "eu"})
        assert result.is_error is False
        assert invoke.await_args.kwargs["arguments"] == {"region": "eu"}


class TestUnknownEntityErrors:
    """Not-found answers for tools/prompts/resources: native shapes, never SDK catch-all defaults."""

    @staticmethod
    def _fake_db(monkeypatch):
        mock_db = MagicMock()

        @asynccontextmanager
        async def fake_get_db():
            yield mock_db

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)

    @pytest.mark.asyncio
    async def test_unknown_tool_returns_native_iserror_result(self, monkeypatch):
        """ToolNotFoundError becomes an isError CallToolResult, matching native servers of both eras."""
        self._fake_db(monkeypatch)
        monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(side_effect=ToolNotFoundError("Tool not found: missing_tool")))

        result = await call_tool("missing_tool", {})
        assert isinstance(result, types.CallToolResult)
        assert result.is_error is True
        assert result.content[0].text == "Unknown tool: missing_tool"

    @pytest.mark.asyncio
    async def test_error_code_in_meta_reaches_the_client(self, monkeypatch):
        """The upstream error code the service preserved in the result's _meta is carried through the egress."""
        # First-Party
        from mcpgateway.common.models import TextContent, ToolResult
        from mcpgateway.services.tool_service import TOOL_ERROR_CODE

        self._fake_db(monkeypatch)
        relayed = ToolResult(content=[TextContent(type="text", text="Unknown tool: routed")], is_error=True, meta={TOOL_ERROR_CODE: {"code": -32602}})
        monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=relayed))

        result = await call_tool("routed", {})

        assert isinstance(result, types.CallToolResult)
        assert result.is_error is True
        assert result.content[0].text == "Unknown tool: routed"
        assert result.meta == {TOOL_ERROR_CODE: {"code": -32602}}

    @pytest.mark.asyncio
    async def test_invocation_failure_returns_iserror_result(self, monkeypatch):
        """ToolInvocationError (eg: timeouts) becomes an isError result carrying the reason."""
        self._fake_db(monkeypatch)
        monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(side_effect=ToolInvocationError("Tool invocation failed: upstream event too large")))

        result = await call_tool("big_tool", {})
        assert isinstance(result, types.CallToolResult)
        assert result.is_error is True
        assert result.content[0].text == "Tool invocation failed: upstream event too large"

    @pytest.mark.asyncio
    async def test_plugin_violation_returns_iserror_result(self, monkeypatch):
        """PluginViolationError (a plugin denying the call) becomes an isError result carrying the plugin's message."""
        self._fake_db(monkeypatch)
        message = "tool_pre_invoke blocked by plugin RateLimiterPlugin: RATE_LIMIT - Rate limit exceeded (Rate limit exceeded)"
        violation = PluginViolation(reason="Rate limit exceeded", description="Rate limit exceeded", code="RATE_LIMIT", details={})
        monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(side_effect=PluginViolationError(message=message, violation=violation)))

        result = await call_tool("rate_limited_tool", {})
        assert isinstance(result, types.CallToolResult)
        assert result.is_error is True
        assert result.content[0].text == message

    @pytest.mark.asyncio
    async def test_unknown_prompt_raises_invalid_params(self, monkeypatch):
        """PromptNotFoundError becomes MCPError(-32602) with the prompt name in the message."""
        self._fake_db(monkeypatch)
        monkeypatch.setattr(prompt_service, "get_prompt", AsyncMock(side_effect=PromptNotFoundError("Prompt not found: missing_prompt")))

        with pytest.raises(MCPError) as exc_info:
            await get_prompt("missing_prompt")
        assert exc_info.value.error.code == types.INVALID_PARAMS
        assert exc_info.value.error.message == "Unknown prompt: missing_prompt"

    @pytest.mark.asyncio
    async def test_prompt_validation_error_raises_invalid_params(self, monkeypatch):
        """A missing required argument becomes MCPError(-32602) carrying the service's message, which names the argument."""
        self._fake_db(monkeypatch)
        monkeypatch.setattr(prompt_service, "get_prompt", AsyncMock(side_effect=PromptValidationError("Missing required arguments: name")))

        with pytest.raises(MCPError) as exc_info:
            await get_prompt("greeting", {})
        assert exc_info.value.error.code == types.INVALID_PARAMS
        assert exc_info.value.error.message == "Missing required arguments: name"

    @pytest.mark.asyncio
    async def test_upstream_prompt_error_is_relayed_as_the_upstream_json_rpc_error(self, monkeypatch):
        """PromptUpstreamError becomes an MCPError carrying the upstream's code, message and data."""
        self._fake_db(monkeypatch)
        monkeypatch.setattr(prompt_service, "get_prompt", AsyncMock(side_effect=PromptUpstreamError(-32602, "Invalid params from the strict upstream", {"argument": "name"})))

        with pytest.raises(MCPError) as exc_info:
            await get_prompt("remote_prompt", {"name": "x"})
        assert exc_info.value.error.code == -32602
        assert exc_info.value.error.message == "Invalid params from the strict upstream"
        assert exc_info.value.error.data == {"argument": "name"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sent, forwarded", [pytest.param(None, {}, id="omitted"), pytest.param({"name": "x"}, {"name": "x"}, id="given")])
    async def test_get_prompt_adapter_always_asks_for_a_rendered_prompt(self, monkeypatch, sent, forwarded):
        """Over MCP an omitted arguments field becomes an empty dict (a render request); given arguments are forwarded unchanged."""
        handler = AsyncMock(return_value=types.GetPromptResult(messages=[]))
        monkeypatch.setattr(tr, "get_prompt", handler)

        await tr._adapt_get_prompt(object(), SimpleNamespace(name="greeting", arguments=sent))

        handler.assert_awaited_once_with("greeting", forwarded)

    @pytest.mark.asyncio
    async def test_unknown_resource_raises_invalid_params(self, monkeypatch):
        """ResourceNotFoundError becomes MCPError(-32602) with the URI in the message."""
        self._fake_db(monkeypatch)
        monkeypatch.setattr(resource_service, "read_resource", AsyncMock(side_effect=ResourceNotFoundError("Resource not found: missing://resource")))

        with pytest.raises(MCPError) as exc_info:
            await read_resource("missing://resource")
        assert exc_info.value.error.code == types.INVALID_PARAMS
        assert exc_info.value.error.message == "Unknown resource: missing://resource"

    @pytest.mark.asyncio
    async def test_uncontented_cache_resource_still_returns_empty(self, monkeypatch):
        """Cache-mode rows without ingested content keep the historical "" answer (P1, not B1)."""
        self._fake_db(monkeypatch)
        monkeypatch.setattr(resource_service, "read_resource", AsyncMock(side_effect=ValueError("Resource has no content")))

        assert await read_resource("poc://cached/empty") == ""


class TestProgressRelay:
    """call_tool wires an upstream progress relay into tool invocation."""

    @staticmethod
    def _patch_db(monkeypatch):
        """Hand the handler a throwaway DB session."""
        db_session = MagicMock()

        @asynccontextmanager
        async def db_session_override():
            yield db_session

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", db_session_override)

    @staticmethod
    def _patch_invoke_tool(monkeypatch):
        """Replace tool invocation with a spy; returns the dict its kwargs are captured into."""
        captured = {}

        async def capture_invoke_kwargs(**kwargs):
            captured.update(kwargs)
            return MagicMock(content=[])

        monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(side_effect=capture_invoke_kwargs))
        return captured

    @staticmethod
    def _ctx(protocol_version="2026-07-28"):
        """Build a fake request context with an awaitable downstream session."""
        ctx = MagicMock()
        ctx.meta = None
        ctx.protocol_version = protocol_version
        ctx.session.report_progress = AsyncMock()
        return ctx

    @pytest.mark.asyncio
    async def test_tool_invoke_receives_progress_callback(self, monkeypatch):
        """Outside a live request context, invoke_tool gets no relay."""
        self._patch_db(monkeypatch)
        captured = self._patch_invoke_tool(monkeypatch)

        result = await call_tool("any_tool", {})
        assert result == []

        assert captured["progress_callback"] is None

    @pytest.mark.asyncio
    async def test_relay_forwards_to_downstream_session(self, monkeypatch):
        """A legacy tools/call keeps relaying to session.report_progress."""
        self._patch_db(monkeypatch)
        captured = self._patch_invoke_tool(monkeypatch)

        downstream_ctx = self._ctx("2025-11-25")

        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=downstream_ctx):
            await call_tool("any_tool", {})
            await captured["progress_callback"](2.0, 8.0, "step 2 of 8")

        downstream_ctx.session.report_progress.assert_awaited_once_with(2.0, 8.0, "step 2 of 8")

    def test_relay_none_without_request_context(self):
        """No request context yields no relay."""
        assert tr._downstream_progress_relay() is None

    def test_relay_none_for_legacy_by_default(self):
        """Legacy peers get a relay only when include_legacy is set."""
        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=self._ctx("2025-11-25")):
            assert tr._downstream_progress_relay() is None
            assert callable(tr._downstream_progress_relay(include_legacy=True))

    @pytest.mark.asyncio
    async def test_relay_forwards_for_modern(self):
        """A modern peer's relay forwards progress, total and message verbatim."""
        ctx = self._ctx()
        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=ctx):
            relay = tr._downstream_progress_relay()
        await relay(2.0, 8.0, "step 2 of 8")
        ctx.session.report_progress.assert_awaited_once_with(2.0, 8.0, "step 2 of 8")

    @pytest.mark.asyncio
    async def test_relay_uses_captured_session(self):
        """The relay keeps the session it was built with, not the current request context."""
        first, second = self._ctx(), self._ctx()
        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=first):
            relay = tr._downstream_progress_relay()
        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=second):
            await relay(1.0, None, None)
        first.session.report_progress.assert_awaited_once_with(1.0, None, None)
        second.session.report_progress.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_relay_swallows_report_errors(self):
        """A closed downstream stream never fails the request."""
        ctx = self._ctx()
        ctx.session.report_progress = AsyncMock(side_effect=RuntimeError("closed"))
        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=ctx):
            relay = tr._downstream_progress_relay()
        await relay(1.0, None, None)
        ctx.session.report_progress.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("era", "expect_relay"), [("2026-07-28", True), ("2025-11-25", False)])
    async def test_direct_proxy_gets_modern_only_relay(self, monkeypatch, era, expect_relay):
        """The direct-proxy branch relays progress for modern peers only."""
        gateway = MagicMock(id="gw-direct", gateway_mode="direct_proxy")
        db = MagicMock()
        db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=gateway)))

        @asynccontextmanager
        async def fake_get_db():
            yield db

        direct = AsyncMock(return_value=MagicMock())
        monkeypatch.setattr(tr, "get_db", fake_get_db)
        monkeypatch.setattr(tr, "extract_gateway_id_from_headers", lambda _headers: "gw-direct")
        monkeypatch.setattr(tr, "check_gateway_access", AsyncMock(return_value=True))
        monkeypatch.setattr(tr, "_check_scoped_permission", lambda *_a, **_k: True)
        monkeypatch.setattr(tr, "_check_streamable_permission", AsyncMock(return_value=True))
        monkeypatch.setattr(tr.settings, "mcpgateway_direct_proxy_enabled", True)
        monkeypatch.setattr(tr.tool_service, "invoke_tool_direct", direct)
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@test.com", "teams": ["team1"], "is_admin": False, "is_authenticated": True})

        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=self._ctx(era)):
            await call_tool("any_tool", {})

        relay = direct.await_args.kwargs["progress_callback"]
        assert callable(relay) if expect_relay else relay is None

    @pytest.mark.asyncio
    async def test_complete_passes_modern_progress_relay(self, monkeypatch):
        """The completion handler hands the modern-only relay to the service."""

        @asynccontextmanager
        async def fake_get_db():
            yield MagicMock()

        relay = MagicMock(drain=AsyncMock())
        relay_calls = []

        def fake_relay(**kwargs):
            relay_calls.append(kwargs)
            return relay

        monkeypatch.setattr(tr, "get_db", fake_get_db)
        monkeypatch.setattr(tr, "_downstream_progress_relay", fake_relay)
        with patch.object(tr, "completion_service") as mock_cs:
            mock_cs.handle_completion = AsyncMock(return_value={"completion": {"values": [], "total": 0, "hasMore": False}})
            await tr.complete(types.PromptReference(type="ref/prompt", name="p"), {"name": "arg", "value": "v"})

        assert mock_cs.handle_completion.await_args.kwargs["progress_callback"] is relay
        assert relay_calls == [{}]
        relay.drain.assert_awaited_once_with()

    @staticmethod
    def _blocking_relay():
        """Build a relay whose downstream send blocks until the returned event is set."""
        release = asyncio.Event()
        session = MagicMock()

        async def blocked_send(*_args):
            await release.wait()

        session.report_progress = AsyncMock(side_effect=blocked_send)
        return tr._ProgressRelay(session), session, release

    @pytest.mark.asyncio
    async def test_relay_drain_waits_for_inflight_sends(self):
        """drain returns only after every in-flight send has finished."""
        relay, session, release = self._blocking_relay()
        send = asyncio.create_task(relay(1.0, 2.0, "a"))
        await asyncio.sleep(0)
        drain = asyncio.create_task(relay.drain())
        await asyncio.sleep(0.05)
        assert not drain.done()

        release.set()
        async with asyncio.timeout(1):
            await drain
        await send
        session.report_progress.assert_awaited_once_with(1.0, 2.0, "a")

    @pytest.mark.asyncio
    async def test_relay_drain_caps_wait(self):
        """A stalled downstream reader never hangs the call past the drain cap."""
        relay, _session, _release = self._blocking_relay()
        send = asyncio.create_task(relay(1.0, None, None))
        async with asyncio.timeout(1):
            await relay.drain(timeout=0.05)
        assert not send.done()
        send.cancel()
        await asyncio.gather(send, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_relay_send_survives_upstream_cancel(self):
        """Cancelling the upstream task group never aborts a progress send already in flight."""
        release = asyncio.Event()
        completed = []
        session = MagicMock()

        async def blocked_send(*args):
            await release.wait()
            completed.append(args)

        session.report_progress = blocked_send
        relay = tr._ProgressRelay(session)
        async with asyncio.timeout(1):
            async with anyio.create_task_group() as upstream:
                upstream.start_soon(relay, 1.0, 2.0, "a")
                await anyio.sleep(0)
                upstream.cancel_scope.cancel()
                asyncio.get_running_loop().call_later(0.05, release.set)
        assert completed == [(1.0, 2.0, "a")]
        assert relay._inflight == 0

    @pytest.mark.asyncio
    async def test_relay_send_cap_marks_stalled(self, monkeypatch):
        """A send that hits the cap marks the relay stalled, and later updates return at once without sending."""
        monkeypatch.setattr(tr, "_PROGRESS_SEND_TIMEOUT_SECONDS", 0.05)
        relay, session, _release = self._blocking_relay()
        async with asyncio.timeout(1):
            await relay(1.0, 2.0, "a")
        async with asyncio.timeout(0.01):
            await relay(2.0, 2.0, "b")
        session.report_progress.assert_awaited_once_with(1.0, 2.0, "a")
        assert relay._inflight == 0

    @pytest.mark.asyncio
    async def test_relay_drain_idle_returns_immediately(self):
        """drain with no sends in flight returns at once."""
        relay = tr._ProgressRelay(MagicMock())
        async with asyncio.timeout(0.5):
            await relay.drain()

    @pytest.mark.asyncio
    async def test_relay_drain_counts_failed_sends(self):
        """A failed send still leaves the relay idle."""
        session = MagicMock()
        session.report_progress = AsyncMock(side_effect=RuntimeError("closed"))
        relay = tr._ProgressRelay(session)
        await relay(1.0, None, None)
        async with asyncio.timeout(0.5):
            await relay.drain()

    @pytest.mark.asyncio
    async def test_call_tool_waits_for_spawned_progress(self, monkeypatch):
        """call_tool returns only after a progress send spawned by the upstream client finishes."""
        self._patch_db(monkeypatch)
        release = asyncio.Event()
        ctx = self._ctx()

        async def blocked_send(*_args):
            await release.wait()

        ctx.session.report_progress = AsyncMock(side_effect=blocked_send)

        async def invoke(**kwargs):
            asyncio.get_running_loop().create_task(kwargs["progress_callback"](1.0, 2.0, "a"))
            return MagicMock(content=[])

        monkeypatch.setattr(tool_service, "invoke_tool", invoke)
        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=ctx):
            call = asyncio.create_task(call_tool("any_tool", {}))
            await asyncio.sleep(0.05)
            assert not call.done()
            release.set()
            async with asyncio.timeout(1):
                assert await call == []
        ctx.session.report_progress.assert_awaited_once_with(1.0, 2.0, "a")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fails", [False, True], ids=["success", "error"])
    async def test_direct_proxy_drains_relay(self, monkeypatch, fails):
        """The direct-proxy branch drains its relay on success and on error."""
        gateway = MagicMock(id="gw-direct", gateway_mode="direct_proxy")
        db = MagicMock()
        db.execute = MagicMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=gateway)))

        @asynccontextmanager
        async def fake_get_db():
            yield db

        drain = AsyncMock()
        monkeypatch.setattr(tr._ProgressRelay, "drain", drain)
        monkeypatch.setattr(tr, "get_db", fake_get_db)
        monkeypatch.setattr(tr, "extract_gateway_id_from_headers", lambda _headers: "gw-direct")
        monkeypatch.setattr(tr, "check_gateway_access", AsyncMock(return_value=True))
        monkeypatch.setattr(tr, "_check_scoped_permission", lambda *_a, **_k: True)
        monkeypatch.setattr(tr, "_check_streamable_permission", AsyncMock(return_value=True))
        monkeypatch.setattr(tr.settings, "mcpgateway_direct_proxy_enabled", True)
        monkeypatch.setattr(tr.tool_service, "invoke_tool_direct", AsyncMock(side_effect=RuntimeError("boom") if fails else None))
        tr.request_headers_var.set({"x-context-forge-gateway-id": "gw-direct"})
        tr.user_context_var.set({"email": "user@test.com", "teams": ["team1"], "is_admin": False, "is_authenticated": True})

        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=self._ctx()):
            await call_tool("any_tool", {})

        drain.assert_awaited_once_with()

    @staticmethod
    def _spy_relay(monkeypatch):
        """Replace the relay factory with one that returns a drain spy."""
        relay = MagicMock(drain=AsyncMock())
        monkeypatch.setattr(tr, "_downstream_progress_relay", lambda **_kwargs: relay)
        return relay

    @pytest.mark.asyncio
    async def test_get_prompt_drains_relay_on_error(self, monkeypatch):
        """get_prompt drains its relay when the service raises."""
        self._patch_db(monkeypatch)
        relay = self._spy_relay(monkeypatch)
        monkeypatch.setattr(tr, "_get_request_context_or_default", AsyncMock(return_value=("server-1", {}, {})))
        monkeypatch.setattr(prompt_service, "get_prompt", AsyncMock(side_effect=PromptNotFoundError("missing")))

        with pytest.raises(MCPError):
            await get_prompt("missing", {})
        relay.drain.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_read_resource_drains_relay_on_error(self, monkeypatch):
        """read_resource drains its relay when the service raises."""
        self._patch_db(monkeypatch)
        relay = self._spy_relay(monkeypatch)
        monkeypatch.setattr(resource_service, "read_resource", AsyncMock(side_effect=ResourceNotFoundError("missing")))

        with pytest.raises(MCPError):
            await read_resource("missing://resource")
        relay.drain.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_complete_drains_relay_on_error(self, monkeypatch):
        """complete drains its relay when the service raises."""
        self._patch_db(monkeypatch)
        relay = self._spy_relay(monkeypatch)
        with patch.object(tr, "completion_service") as mock_cs:
            mock_cs.handle_completion = AsyncMock(side_effect=RuntimeError("boom"))
            await tr.complete(types.PromptReference(type="ref/prompt", name="p"), {"name": "arg", "value": "v"})
        relay.drain.assert_awaited_once_with()


class TestMrtrElicitation:
    """Modern-era MRTR elicitation pass-through in call_tool."""

    @pytest.mark.asyncio
    async def test_input_required_result_returned_raw(self, monkeypatch):
        """ToolInputRequired from the service surfaces as a raw InputRequiredResult."""
        TestProgressRelay._patch_db(monkeypatch)

        question = types.InputRequiredResult(inputRequests=None, requestState="sealed-token")
        monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(side_effect=ToolInputRequired(question)))

        result = await call_tool("asking_tool", {})
        assert result is question

    @pytest.mark.asyncio
    async def test_modern_request_forwards_answer_round(self, monkeypatch):
        """A modern-era request's input_responses and request_state reach invoke_tool, with MRTR allowed."""
        TestProgressRelay._patch_db(monkeypatch)
        captured = TestProgressRelay._patch_invoke_tool(monkeypatch)

        downstream_ctx = MagicMock()
        downstream_ctx.meta = None
        downstream_ctx.protocol_version = "2026-07-28"
        downstream_ctx.params = {
            "name": "asking_tool",
            "inputResponses": {"color-q": {"action": "accept", "content": {"color": "blue"}}},
            "requestState": "sealed-token",
        }

        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=downstream_ctx):
            await call_tool("asking_tool", {})

        assert captured["allow_input_required"] is True
        assert captured["request_state"] == "sealed-token"
        answer = captured["input_responses"]["color-q"]
        assert answer.action == "accept"
        assert answer.content == {"color": "blue"}

    @pytest.mark.asyncio
    async def test_legacy_request_does_not_allow_mrtr(self, monkeypatch):
        """A handshake-era request leaves MRTR disallowed (scoping: legacy clients keep no-elicitation)."""
        TestProgressRelay._patch_db(monkeypatch)
        captured = TestProgressRelay._patch_invoke_tool(monkeypatch)

        downstream_ctx = MagicMock()
        downstream_ctx.meta = None
        downstream_ctx.protocol_version = "2025-11-25"
        downstream_ctx.params = {"name": "asking_tool"}

        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=downstream_ctx):
            await call_tool("asking_tool", {})

        assert captured["allow_input_required"] is False
        assert captured["input_responses"] is None


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rejects_cached_revoked_token(monkeypatch):
    """Cached revoked tokens must not become authenticated fallback contexts."""
    from mcpgateway.cache.auth_cache import CachedAuthContext

    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(
        return_value=CachedAuthContext(
            user={"email": "revoked@example.com", "is_admin": False, "is_active": True},
            is_token_revoked=True,
        )
    )
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="revoked@example.com"))

    with pytest.raises(HTTPException, match="Token has been revoked"):
        await tr._normalize_jwt_payload({"sub": "revoked@example.com", "jti": "revoked-jti", "token_use": "session"})


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rejects_cached_inactive_user(monkeypatch):
    """Cached inactive users must not become authenticated fallback contexts."""
    from mcpgateway.cache.auth_cache import CachedAuthContext

    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(
        return_value=CachedAuthContext(
            user={"email": "disabled@example.com", "is_admin": False, "is_active": False},
            is_token_revoked=False,
        )
    )
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="disabled@example.com"))

    with pytest.raises(HTTPException, match="Account disabled"):
        await tr._normalize_jwt_payload({"sub": "disabled@example.com", "jti": "disabled-jti", "token_use": "session"})


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rejects_cached_missing_user_when_required(monkeypatch):
    """Strict user-in-DB mode must reject a cache hit without a user record."""
    from mcpgateway.cache.auth_cache import CachedAuthContext

    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=CachedAuthContext(user=None, is_token_revoked=False))
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)
    monkeypatch.setattr(tr.settings, "require_user_in_db", True)
    monkeypatch.setattr(tr.settings, "platform_admin_email", "admin@example.com")
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="missing@example.com"))

    with pytest.raises(HTTPException, match="User not found in database"):
        await tr._normalize_jwt_payload({"sub": "missing@example.com", "jti": "missing-jti", "token_use": "session"})


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rejects_batched_revoked_token(monkeypatch):
    """Batched revoked tokens must not become authenticated fallback contexts."""
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", True)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="batched-revoked@example.com"))
    monkeypatch.setattr(
        "mcpgateway.auth._get_auth_context_batched_sync",
        MagicMock(
            return_value={
                "user": {"email": "batched-revoked@example.com", "is_admin": False, "is_active": True},
                "is_token_revoked": True,
                "team_ids": [],
            }
        ),
    )

    with pytest.raises(HTTPException, match="Token has been revoked"):
        await tr._normalize_jwt_payload({"sub": "batched-revoked@example.com", "jti": "batched-jti", "token_use": "session"})


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rejects_stale_api_token_membership(monkeypatch):
    """API and legacy team claims must be validated against current membership."""
    from mcpgateway.cache.auth_cache import CachedAuthContext

    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(
        return_value=CachedAuthContext(
            user={"email": "stale@example.com", "is_admin": False, "is_active": True},
            is_token_revoked=False,
        )
    )
    auth_cache.get_team_membership_valid_sync.return_value = False
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "require_user_in_db", False)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="stale@example.com"))
    monkeypatch.setattr("mcpgateway.auth.normalize_token_teams", lambda _payload: ["team-stale"])

    with pytest.raises(HTTPException, match="no longer a member"):
        await tr._normalize_jwt_payload({"sub": "stale@example.com", "jti": "stale-jti", "token_use": "api", "teams": ["team-stale"]})


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rejects_batched_inactive_user(monkeypatch):
    """Batched inactive users must not become authenticated fallback contexts."""
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", True)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="batched-disabled@example.com"))
    monkeypatch.setattr(
        "mcpgateway.auth._get_auth_context_batched_sync",
        MagicMock(
            return_value={
                "user": {"email": "batched-disabled@example.com", "is_admin": False, "is_active": False},
                "is_token_revoked": False,
                "team_ids": [],
            }
        ),
    )

    with pytest.raises(HTTPException, match="Account disabled"):
        await tr._normalize_jwt_payload({"sub": "batched-disabled@example.com", "jti": "batched-disabled-jti", "token_use": "session"})


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rejects_batched_missing_user_when_required(monkeypatch):
    """Strict user-in-DB mode must reject a missing batched user."""
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", True)
    monkeypatch.setattr(tr.settings, "require_user_in_db", True)
    monkeypatch.setattr(tr.settings, "platform_admin_email", "admin@example.com")
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="batched-missing@example.com"))
    monkeypatch.setattr(
        "mcpgateway.auth._get_auth_context_batched_sync",
        MagicMock(return_value={"user": None, "is_token_revoked": False, "team_ids": []}),
    )

    with pytest.raises(HTTPException, match="User not found in database"):
        await tr._normalize_jwt_payload({"sub": "batched-missing@example.com", "jti": "batched-missing-jti", "token_use": "session"})


@pytest.mark.asyncio
async def test_normalize_jwt_payload_continues_when_batch_cache_write_fails(monkeypatch):
    """A cache-write failure must not reject an otherwise valid JWT."""
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    auth_cache.set_auth_context = AsyncMock(side_effect=RuntimeError("cache unavailable"))
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", True)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="cache-write@example.com"))
    monkeypatch.setattr(
        "mcpgateway.auth._get_auth_context_batched_sync",
        MagicMock(
            return_value={
                "user": {"email": "cache-write@example.com", "is_admin": False, "is_active": True},
                "is_token_revoked": False,
                "team_ids": [],
            }
        ),
    )

    result = await tr._normalize_jwt_payload({"sub": "cache-write@example.com", "jti": "cache-write-jti", "token_use": "api", "teams": []})

    assert result["email"] == "cache-write@example.com"
    assert result["is_authenticated"] is True


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rejects_direct_revoked_token(monkeypatch):
    """Direct fallback lookup must reject revoked tokens."""
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", False)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="direct-revoked@example.com"))
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", MagicMock(return_value=True))

    with pytest.raises(HTTPException, match="Token has been revoked"):
        await tr._normalize_jwt_payload({"sub": "direct-revoked@example.com", "jti": "direct-revoked-jti", "token_use": "session"})


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rejects_direct_inactive_user(monkeypatch):
    """Direct fallback lookup must reject inactive users."""
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", False)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="direct-disabled@example.com"))
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", MagicMock(return_value=False))
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", MagicMock(return_value=SimpleNamespace(is_active=False, is_admin=False)))

    with pytest.raises(HTTPException, match="Account disabled"):
        await tr._normalize_jwt_payload({"sub": "direct-disabled@example.com", "jti": "direct-disabled-jti", "token_use": "session"})


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rejects_direct_missing_user_when_required(monkeypatch):
    """Strict user-in-DB mode must reject a missing direct user."""
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", False)
    monkeypatch.setattr(tr.settings, "require_user_in_db", True)
    monkeypatch.setattr(tr.settings, "platform_admin_email", "admin@example.com")
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="direct-missing@example.com"))
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", MagicMock(return_value=False))
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", MagicMock(return_value=None))

    with pytest.raises(HTTPException, match="User not found in database"):
        await tr._normalize_jwt_payload({"sub": "direct-missing@example.com", "jti": "direct-missing-jti", "token_use": "session"})


def _mock_membership_session(monkeypatch, memberships):
    """Patch membership sessions with deterministic team rows."""
    db = MagicMock()
    db.execute.return_value.scalars.return_value.all.return_value = memberships
    session = MagicMock()
    session.__enter__.return_value = db
    session.__exit__.return_value = False

    def _get_db():
        yield db

    monkeypatch.setattr("mcpgateway.auth.SessionLocal", MagicMock(return_value=session))
    monkeypatch.setattr("mcpgateway.db.get_db", _get_db)


@pytest.mark.asyncio
async def test_normalize_jwt_payload_validates_membership_on_cache_miss(monkeypatch):
    """API team claims must be confirmed by the database on cache miss."""
    auth_cache = MagicMock()
    auth_cache.get_team_membership_valid_sync.return_value = None
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", False)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="member@example.com"))
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", MagicMock(return_value=False))
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", MagicMock(return_value=SimpleNamespace(is_active=True, is_admin=False)))
    monkeypatch.setattr("mcpgateway.auth.normalize_token_teams", lambda _payload: ["team-a"])
    _mock_membership_session(monkeypatch, ["team-a"])

    result = await tr._normalize_jwt_payload({"sub": "member@example.com", "jti": "member-jti", "token_use": "api", "teams": ["team-a"]})

    assert result["teams"] == ["team-a"]
    auth_cache.set_team_membership_valid_sync.assert_called_once_with("member@example.com", ["team-a"], True)


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rejects_missing_membership_on_cache_miss(monkeypatch):
    """API team claims must be rejected when the database membership is absent."""
    auth_cache = MagicMock()
    auth_cache.get_team_membership_valid_sync.return_value = None
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", False)
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="former-member@example.com"))
    monkeypatch.setattr("mcpgateway.auth._check_token_revoked_sync", MagicMock(return_value=False))
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", MagicMock(return_value=SimpleNamespace(is_active=True, is_admin=False)))
    monkeypatch.setattr("mcpgateway.auth.normalize_token_teams", lambda _payload: ["team-removed"])
    _mock_membership_session(monkeypatch, [])

    with pytest.raises(HTTPException, match="no longer a member"):
        await tr._normalize_jwt_payload({"sub": "former-member@example.com", "jti": "former-member-jti", "token_use": "api", "teams": ["team-removed"]})

    auth_cache.set_team_membership_valid_sync.assert_called_once_with("former-member@example.com", ["team-removed"], False)


@pytest.mark.asyncio
async def test_get_request_context_propagates_normalization_http_exception(monkeypatch):
    """Authentication failures from fallback normalization must reach the caller."""
    from unittest.mock import PropertyMock

    token = tr.server_id_var.set("default_server_id")
    mock_request = MagicMock()
    mock_request.url.path = "/mcp"
    mock_request.headers = {"authorization": "Bearer token"}
    mock_request.cookies = {}
    mock_ctx = MagicMock()
    mock_ctx.request = mock_request

    monkeypatch.setattr(tr, "require_auth_header_first", AsyncMock(return_value={"sub": "revoked@example.com"}))
    monkeypatch.setattr(
        tr,
        "_normalize_jwt_payload",
        AsyncMock(side_effect=HTTPException(status_code=tr.HTTP_401_UNAUTHORIZED, detail="Token has been revoked")),
    )

    try:
        with patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=mock_ctx):
            with pytest.raises(HTTPException, match="Token has been revoked"):
                await tr._get_request_context_or_default()
    finally:
        tr.server_id_var.reset(token)


@pytest.mark.asyncio
async def test_normalize_jwt_payload_rechecks_cached_user_in_strict_mode(monkeypatch):
    """Strict user-in-DB mode must reject a deleted user still present in cache."""
    from mcpgateway.cache.auth_cache import CachedAuthContext

    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(
        return_value=CachedAuthContext(
            user={"email": "deleted@example.com", "is_admin": False, "is_active": True},
            is_token_revoked=False,
        )
    )
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)
    monkeypatch.setattr(tr.settings, "require_user_in_db", True)
    monkeypatch.setattr(tr.settings, "platform_admin_email", "admin@example.com")
    monkeypatch.setattr(tr, "_resolve_jwt_user_email_for_streamable", AsyncMock(return_value="deleted@example.com"))
    monkeypatch.setattr("mcpgateway.auth.resolve_session_teams", AsyncMock(return_value=[]))
    db_lookup = MagicMock(return_value=None)
    monkeypatch.setattr("mcpgateway.auth._get_user_by_email_sync", db_lookup)

    with pytest.raises(HTTPException, match="User not found in database"):
        await tr._normalize_jwt_payload({"sub": "deleted@example.com", "jti": "deleted-jti", "token_use": "session"})

    db_lookup.assert_called_once_with("deleted@example.com")


def test_validate_token_team_membership_checks_cache_and_database(monkeypatch):
    """The shared membership helper validates all claimed teams and caches the result."""
    from mcpgateway.auth import validate_token_team_membership

    auth_cache = MagicMock()
    auth_cache.get_team_membership_valid_sync.return_value = None
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    _mock_membership_session(monkeypatch, ["team-a"])

    assert validate_token_team_membership("member@example.com", ["team-a"]) is True
    auth_cache.set_team_membership_valid_sync.assert_called_once_with("member@example.com", ["team-a"], True)


# ---------------------------------------------------------------------------
# Affinity check span attribute paths (streamablehttp_transport.py lines 4312-4314)
# ---------------------------------------------------------------------------
# Each test drives the real handler path through handle_streamable_http with a
# stubbed pool so the production set_span_attribute calls are exercised rather
# than a copy of the logic.


@pytest.mark.asyncio
async def test_affinity_span_attributes_owner_is_local_worker(monkeypatch):
    """Span attributes report the real owner id and decision='local' when the session
    belongs to the current worker."""
    from contextlib import asynccontextmanager, contextmanager

    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b""})

    # Produce a non-None span so the `if affinity_span is not None:` guard passes.
    _sentinel_span = object()

    @contextmanager
    def _fake_create_span(name, attributes=None):
        yield _sentinel_span

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(tr, "create_span", _fake_create_span)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))

    captured: dict = {}

    def _fake_set_span_attribute(span, key, value):
        captured[key] = value

    monkeypatch.setattr(tr, "set_span_attribute", _fake_set_span_attribute)

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="worker-abc")  # same as patched WORKER_ID

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    scope = _make_scope("/servers/abc-123/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-local-1234")])
    send, _ = _make_send_collector()

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-abc"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)

    await wrapper.shutdown()

    assert captured.get("mcp.affinity.owner") == "worker-abc"
    assert captured.get("mcp.affinity.decision") == "local"


@pytest.mark.asyncio
async def test_affinity_span_attributes_owner_is_different_worker(monkeypatch):
    """Span attributes report decision='forward' when the session is owned by another worker."""
    # Standard
    from contextlib import asynccontextmanager, contextmanager

    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            pass  # unreachable: affinity forwards before SDK

    _sentinel_span = object()

    @contextmanager
    def _fake_create_span(name, attributes=None):
        yield _sentinel_span

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(tr, "create_span", _fake_create_span)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))

    captured: dict = {}

    def _fake_set_span_attribute(span, key, value):
        captured[key] = value

    monkeypatch.setattr(tr, "set_span_attribute", _fake_set_span_attribute)

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value="other-worker")
    mock_pool.forward_to_owner = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b"{}"

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    scope = _make_scope("/servers/abc-123/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-fwd-5678")])
    send, _ = _make_send_collector()
    body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "id": 1})

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="this-worker"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
        patch("mcpgateway.transports.streamablehttp_transport.post_rpc_in_process") as mock_post_rpc,
    ):
        mock_post_rpc.return_value = mock_response
        await wrapper.handle_streamable_http(scope, _make_receive(body), send)

    await wrapper.shutdown()

    assert captured.get("mcp.affinity.owner") == "other-worker"
    assert captured.get("mcp.affinity.decision") == "forward"


@pytest.mark.asyncio
async def test_affinity_span_attributes_no_owner(monkeypatch):
    """Span attributes report owner='none' and decision='local' when the session is unclaimed."""
    from contextlib import asynccontextmanager, contextmanager

    from mcpgateway.transports.streamablehttp_transport import SessionManagerWrapper

    class DummySessionManager:
        @asynccontextmanager
        async def run(self):
            yield self

        async def handle_request(self, scope, receive, send_func):
            await send_func({"type": "http.response.start", "status": 200, "headers": []})
            await send_func({"type": "http.response.body", "body": b""})

    _sentinel_span = object()

    @contextmanager
    def _fake_create_span(name, attributes=None):
        yield _sentinel_span

    monkeypatch.setattr(tr, "StreamableHTTPSessionManager", lambda **kwargs: DummySessionManager())
    monkeypatch.setattr(tr, "create_span", _fake_create_span)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.use_stateful_sessions", True)
    monkeypatch.setattr("mcpgateway.services.server_service.ServerService.entity_exists", AsyncMock(return_value=True))

    captured: dict = {}

    def _fake_set_span_attribute(span, key, value):
        captured[key] = value

    monkeypatch.setattr(tr, "set_span_attribute", _fake_set_span_attribute)

    mock_pool = MagicMock()
    mock_pool.get_session_owner = AsyncMock(return_value=None)  # unclaimed session

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    wrapper = SessionManagerWrapper()
    await wrapper.initialize()
    scope = _make_scope("/servers/abc-123/mcp", method="POST", headers=[(b"mcp-session-id", b"sess-none-9999")])
    send, _ = _make_send_collector()

    with (
        patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
        patch("mcpgateway.services.session_affinity.get_worker_id", return_value="worker-xyz"),
        patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
    ):
        await wrapper.handle_streamable_http(scope, _make_receive(b""), send)

    await wrapper.shutdown()

    assert captured.get("mcp.affinity.owner") == "none"
    assert captured.get("mcp.affinity.decision") == "local"


class TestListCacheDirectives:
    """The modern-path list adapters carry ttlMs (from the catalog TTL) and cacheScope=private."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "adapter, result_key, payload, result_type",
        [
            ("_adapt_list_tools", "tools", [types.Tool(name="t", inputSchema={"type": "object"})], types.ListToolsResult),
            ("_adapt_list_prompts", "prompts", [types.Prompt(name="p")], types.ListPromptsResult),
            ("_adapt_list_resources", "resources", [types.Resource(name="r", uri="test://r")], types.ListResourcesResult),
            ("_adapt_list_resource_templates", "resourceTemplates", [], types.ListResourceTemplatesResult),
        ],
    )
    async def test_list_adapter_sets_ttl_and_private_scope(self, monkeypatch, adapter, result_key, payload, result_type):
        """Each list result carries the catalog TTL for the request's server scope and cacheScope=private."""

        async def fake_handler(_method, _params):
            return {result_key: payload, "nextCursor": "continuation"}

        ttl = AsyncMock(return_value=123_000)
        monkeypatch.setattr(tr, "_list_catalog_page", fake_handler)
        monkeypatch.setattr(tr, "_catalog_ttl_ms", ttl)
        token = tr._request_server_id_var.set("srv-1")
        try:
            result = await getattr(tr, adapter)(object())
        finally:
            tr._request_server_id_var.reset(token)

        assert isinstance(result, result_type)
        assert result.ttl_ms == 123_000
        assert result.cache_scope == "private"
        assert result.next_cursor == "continuation"
        ttl.assert_awaited_once_with("srv-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "resolved_server_id, expected_scope",
        [
            pytest.param("srv-1", "srv-1", id="scoped-to-a-virtual-server"),
            pytest.param("default_server_id", None, id="unscoped"),
        ],
    )
    async def test_discover_resolves_the_request_scope_before_sizing_ttl(self, monkeypatch, resolved_server_id, expected_scope):
        """server/discover resolves the request like the list handlers, so the TTL is sized for the request's server."""
        monkeypatch.setattr(tr, "_resolve_request_context", AsyncMock(return_value=(resolved_server_id, {}, {})))
        ttl = AsyncMock(return_value=300_000)
        monkeypatch.setattr(tr, "_catalog_ttl_ms", ttl)
        ctx = SimpleNamespace(protocol_version="2026-07-28")

        result = await tr._adapt_discover_with_ttl_cache_scope(ctx, None)

        assert isinstance(result, types.DiscoverResult)
        assert "2026-07-28" in result.supported_versions
        assert result.capabilities is not None
        assert result.ttl_ms == 300_000
        assert result.cache_scope == "private"
        ttl.assert_awaited_once_with(expected_scope)
        assert tr._v2_request_ctx.get() is None

    @pytest.mark.asyncio
    async def test_list_adapter_sizes_ttl_from_the_resolved_scope_through_the_real_helper(self, monkeypatch):
        """No prepopulated scope and no mocked TTL: the handler resolves the request, the real helper queries the upstreams' intervals."""

        async def fake_list_tools(_method, _params):
            await tr._get_request_context_or_default()  # what the real handler does first
            return {"tools": []}

        mock_db = MagicMock()
        mock_db.execute.return_value.scalars.return_value.all.return_value = [900]

        @asynccontextmanager
        async def fake_get_db():
            yield mock_db

        monkeypatch.setattr(tr, "_list_catalog_page", fake_list_tools)
        monkeypatch.setattr(tr, "_resolve_request_context", AsyncMock(return_value=("srv-1", {}, {})))
        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
        with patch("mcpgateway.transports.streamablehttp_transport.settings", SimpleNamespace(health_check_interval=60, gateway_auto_refresh_interval=300)):
            result = await tr._adapt_list_tools(object())

        assert result.ttl_ms == 900_000
        assert result.cache_scope == "private"
        assert mock_db.execute.call_count == 1

    @pytest.mark.asyncio
    async def test_denied_list_never_computes_a_ttl(self, monkeypatch):
        """Authentication and authorization run inside the handler; when they refuse, no TTL is derived and the refusal propagates."""
        # Third-Party
        from fastapi import HTTPException

        async def refusing_list_tools(_method, _params):
            raise HTTPException(status_code=401, detail="Not authenticated")

        ttl = AsyncMock(return_value=300_000)
        monkeypatch.setattr(tr, "_list_catalog_page", refusing_list_tools)
        monkeypatch.setattr(tr, "_catalog_ttl_ms", ttl)

        with pytest.raises(HTTPException):
            await tr._adapt_list_tools(object())

        ttl.assert_not_awaited()
        assert tr._v2_request_ctx.get() is None

    @pytest.mark.asyncio
    async def test_context_resolver_records_the_server_scope(self, monkeypatch):
        """_get_request_context_or_default stores the resolved server id where the adapters read it."""
        monkeypatch.setattr(tr, "_resolve_request_context", AsyncMock(return_value=("srv-9", {}, {})))

        assert await tr._get_request_context_or_default() == ("srv-9", {}, {})
        assert tr._request_server_id_var.get() == "srv-9"

        monkeypatch.setattr(tr, "_resolve_request_context", AsyncMock(return_value=("default_server_id", {}, {})))

        assert await tr._get_request_context_or_default() == ("default_server_id", {}, {})
        assert tr._request_server_id_var.get() is None


class TestReadCacheDirectives:
    """resources/read relays the upstream's ttlMs, always with cacheScope private; DB-served content gets ttlMs 0."""

    @pytest.mark.asyncio
    async def test_read_adapter_relays_the_upstream_directive(self, monkeypatch):
        """When the service recorded an upstream directive, the result carries it."""
        contents = [types.TextResourceContents(uri="test://r", text="hello")]
        monkeypatch.setattr(tr, "read_resource", AsyncMock(return_value=contents))
        token = tr.upstream_read_cache_var.set({"ttl_ms": 60_000, "cache_scope": "private"})
        try:
            result = await tr._adapt_read_resource(object(), SimpleNamespace(uri="test://r"))
        finally:
            tr.upstream_read_cache_var.reset(token)

        assert result.contents == contents
        assert result.ttl_ms == 60_000
        assert result.cache_scope == "private"

    @pytest.mark.asyncio
    async def test_read_adapter_defaults_when_no_upstream_was_read(self, monkeypatch):
        """Content served from the gateway's own store: ttlMs 0, cacheScope private, set explicitly."""
        monkeypatch.setattr(tr, "read_resource", AsyncMock(return_value="hello"))
        token = tr.upstream_read_cache_var.set(None)
        try:
            result = await tr._adapt_read_resource(object(), SimpleNamespace(uri="test://r"))
        finally:
            tr.upstream_read_cache_var.reset(token)

        assert result.contents[0].text == "hello"
        assert result.ttl_ms == 0
        assert result.cache_scope == "private"

    @pytest.mark.asyncio
    async def test_read_adapter_relays_the_directive_for_binary_content(self, monkeypatch):
        """A binary resource read from an upstream carries the directive like a text one."""
        monkeypatch.setattr(tr, "read_resource", AsyncMock(return_value=b"\x00\x01binary"))
        token = tr.upstream_read_cache_var.set({"ttl_ms": 60_000, "cache_scope": "private"})
        try:
            result = await tr._adapt_read_resource(object(), SimpleNamespace(uri="test://blob"))
        finally:
            tr.upstream_read_cache_var.reset(token)

        assert isinstance(result.contents[0], types.BlobResourceContents)
        assert result.ttl_ms == 60_000
        assert result.cache_scope == "private"

    @pytest.mark.asyncio
    async def test_read_handler_leaves_no_directive_when_the_read_raises(self, monkeypatch):
        """A failing read must not leave an earlier directive behind for a later result."""
        mock_db = MagicMock()

        @asynccontextmanager
        async def fake_get_db():
            yield mock_db

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_request_context_or_default", AsyncMock(return_value=(None, {}, {})))
        monkeypatch.setattr(tr.resource_service, "read_resource", AsyncMock(side_effect=RuntimeError("upstream down")))
        token = tr.upstream_read_cache_var.set({"ttl_ms": 999, "cache_scope": "private"})
        try:
            with pytest.raises(Exception):
                await tr.read_resource("test://r")
            assert tr.upstream_read_cache_var.get() is None
        finally:
            tr.upstream_read_cache_var.reset(token)

    @pytest.mark.asyncio
    async def test_read_handler_clears_a_stale_directive_before_reading(self, monkeypatch):
        """A directive left over from an earlier read in the same context must not leak into this one."""
        mock_db = MagicMock()

        @asynccontextmanager
        async def fake_get_db():
            yield mock_db

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport._get_request_context_or_default", AsyncMock(return_value=(None, {}, {})))
        monkeypatch.setattr(tr.resource_service, "read_resource", AsyncMock(return_value=SimpleNamespace(text="hello", blob=None, mime_type="text/plain", meta=None)))
        token = tr.upstream_read_cache_var.set({"ttl_ms": 999, "cache_scope": "public"})
        try:
            await tr.read_resource("test://r")
            assert tr.upstream_read_cache_var.get() is None
        finally:
            tr.upstream_read_cache_var.reset(token)


class TestCatalogTtl:
    """``ttlMs`` for the gateway's lists: the shortest effective refresh interval among the upstreams that feed them."""

    _settings = SimpleNamespace(health_check_interval=60, gateway_auto_refresh_interval=300)

    @staticmethod
    def _fake_db(monkeypatch, intervals):
        """A db whose single query returns ``intervals`` (the distinct refresh intervals of the server's upstreams)."""
        mock_db = MagicMock()
        mock_db.execute.return_value.scalars.return_value.all.return_value = intervals

        @asynccontextmanager
        async def fake_get_db():
            yield mock_db

        monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
        return mock_db

    @pytest.mark.asyncio
    async def test_unscoped_request_uses_the_global_default(self, monkeypatch):
        """No server scope: the global auto-refresh interval, in milliseconds, and no query."""
        mock_db = self._fake_db(monkeypatch, intervals=[])
        with patch("mcpgateway.transports.streamablehttp_transport.settings", self._settings):
            assert await tr._catalog_ttl_ms(None) == 300_000
        mock_db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_scoped_request_takes_the_shortest_effective_interval(self, monkeypatch):
        """Two upstreams, one overriding to 900s and one on the default: the default wins as the shorter."""
        self._fake_db(monkeypatch, intervals=[900, None])
        with patch("mcpgateway.transports.streamablehttp_transport.settings", self._settings):
            assert await tr._catalog_ttl_ms("srv-1") == 300_000

    @pytest.mark.asyncio
    async def test_override_shorter_than_the_health_check_interval_is_floored_to_it(self, monkeypatch):
        """A 30s override cannot refresh faster than the 60s loop that drives refreshes, so the TTL says 60s."""
        self._fake_db(monkeypatch, intervals=[30])
        with patch("mcpgateway.transports.streamablehttp_transport.settings", self._settings):
            assert await tr._catalog_ttl_ms("srv-1") == 60_000

    def test_zero_override_means_refresh_every_loop_and_is_floored_to_the_health_check_interval(self):
        """An override of 0 (not reachable via the API, whose minimum is 60) refreshes on every loop pass, so the TTL is the loop interval."""
        with patch("mcpgateway.transports.streamablehttp_transport.settings", self._settings):
            assert tr._upstream_refresh_seconds(0) == 60
            assert tr._upstream_refresh_seconds(None) == 300

    @pytest.mark.asyncio
    async def test_scoped_request_issues_exactly_one_query(self, monkeypatch):
        """The intervals come from a single statement over the association tables; no item objects are loaded."""
        mock_db = self._fake_db(monkeypatch, intervals=[900])
        with patch("mcpgateway.transports.streamablehttp_transport.settings", self._settings):
            assert await tr._catalog_ttl_ms("srv-1") == 900_000
        assert mock_db.execute.call_count == 1
        mock_db.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_unknown_server_or_server_without_upstreams_falls_back_to_the_default(self, monkeypatch):
        """An unknown server id, or a server with only local items, yields no intervals: the default applies."""
        self._fake_db(monkeypatch, intervals=[])
        with patch("mcpgateway.transports.streamablehttp_transport.settings", self._settings):
            assert await tr._catalog_ttl_ms("srv-unknown") == 300_000

    @pytest.mark.asyncio
    async def test_lookup_failure_means_no_caching_and_is_logged(self, monkeypatch, caplog):
        """A failing lookup never breaks a list, but the client is told not to cache and a warning is logged."""
        mock_db = self._fake_db(monkeypatch, intervals=[900])
        mock_db.execute.side_effect = RuntimeError("db down")
        with patch("mcpgateway.transports.streamablehttp_transport.settings", self._settings), caplog.at_level("WARNING", logger="mcpgateway.transports.streamablehttp_transport"):
            assert await tr._catalog_ttl_ms("srv-1") == 0
        assert any("Could not derive the catalog TTL" in r.getMessage() for r in caplog.records)


class TestRequestMetaLimitsAndUpstreamResourceErrors:
    """Issue #6568: oversize ``_meta`` is -32602 on every method; an upstream resource error keeps its code."""

    ENVELOPE = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "c", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
    }

    @staticmethod
    def _with_meta(monkeypatch, meta, era="2026-07-28"):
        TestUnknownEntityErrors._fake_db(monkeypatch)
        ctx = SimpleNamespace(meta=meta, session=None, protocol_version=era, params={})
        return patch.object(type(tr.mcp_app), "request_context", new_callable=PropertyMock, return_value=ctx)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "meta, fragment",
        [
            pytest.param({"k": "x" * 5000}, "maximum size", id="too_many_bytes"),
            pytest.param({f"k{i}": 1 for i in range(17)}, "maximum key count", id="too_many_keys"),
            pytest.param({"too": {"deep": {"by": 1}}}, "maximum nesting depth", id="too_deep"),
        ],
    )
    async def test_oversize_meta_is_invalid_params_on_every_method(self, monkeypatch, meta, fragment):
        """tools/call, prompts/get and resources/read reject bad ``_meta`` with -32602 before any service call."""
        tool_invoke = AsyncMock()
        prompt_get = AsyncMock()
        resource_read = AsyncMock()
        monkeypatch.setattr(tool_service, "invoke_tool", tool_invoke)
        monkeypatch.setattr(prompt_service, "get_prompt", prompt_get)
        monkeypatch.setattr(resource_service, "read_resource", resource_read)

        for call in (lambda: call_tool("t", {}), lambda: get_prompt("p", {}), lambda: read_resource("file:///r")):
            with self._with_meta(monkeypatch, meta):
                with pytest.raises(MCPError) as exc_info:
                    await call()
            assert exc_info.value.error.code == types.INVALID_PARAMS
            assert fragment in exc_info.value.error.message
        tool_invoke.assert_not_awaited()
        prompt_get.assert_not_awaited()
        resource_read.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_modern_envelope_meta_is_accepted(self, monkeypatch):
        """The mandatory modern keys, with nested client capabilities, pass the limits."""
        resource_read = AsyncMock(side_effect=ResourceNotFoundError("nope"))
        monkeypatch.setattr(resource_service, "read_resource", resource_read)
        with self._with_meta(monkeypatch, dict(self.ENVELOPE)):
            with pytest.raises(MCPError) as exc_info:
                await read_resource("file:///r")
        assert exc_info.value.error.message == "Unknown resource: file:///r"
        resource_read.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "era, upstream_code, relayed",
        [
            pytest.param("2026-07-28", -32002, types.INVALID_PARAMS, id="modern_not_found_becomes_invalid_params"),
            pytest.param("2026-07-28", -32601, -32601, id="modern_other_code_unchanged"),
            pytest.param("2025-03-26", -32002, -32002, id="legacy_code_unchanged"),
        ],
    )
    async def test_upstream_resource_error_keeps_its_code(self, monkeypatch, era, upstream_code, relayed):
        """ResourceUpstreamError becomes an MCPError with the upstream's code, message and data."""
        err = ResourceUpstreamError(upstream_code, "upstream says no", {"uri": "x://y"})
        monkeypatch.setattr(resource_service, "read_resource", AsyncMock(side_effect=err))
        token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version=era, meta=None, request=None))
        try:
            with self._with_meta(monkeypatch, None, era):
                with pytest.raises(MCPError) as exc_info:
                    await read_resource("x://y")
        finally:
            tr._v2_request_ctx.reset(token)
        assert exc_info.value.error.code == relayed
        assert exc_info.value.error.message == "upstream says no"
        assert exc_info.value.error.data == {"uri": "x://y"}

    @pytest.mark.asyncio
    async def test_modern_prompt_not_found_from_upstream_becomes_invalid_params(self, monkeypatch):
        """A modern caller never sees the retired -32002 on prompts/get."""
        monkeypatch.setattr(prompt_service, "get_prompt", AsyncMock(side_effect=PromptUpstreamError(-32002, "gone")))
        token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
        try:
            with self._with_meta(monkeypatch, None):
                with pytest.raises(MCPError) as exc_info:
                    await get_prompt("p", {})
        finally:
            tr._v2_request_ctx.reset(token)
        assert exc_info.value.error.code == types.INVALID_PARAMS


# ---------------------------------------------------------------------------
# subscriptions/listen (MCP 2026-07-28)
# ---------------------------------------------------------------------------

_MODERN_LISTEN_CTX = SimpleNamespace(protocol_version="2026-07-28", request_id=1)
_ALL_LIST_KINDS = {"tools_list_changed": True, "prompts_list_changed": True, "resources_list_changed": True}


def _listen_params(**flags):
    """Build listen request params with the given filter flags."""
    return types.SubscriptionsListenRequestParams(notifications=types.SubscriptionFilter(**flags))


def _patch_listen_delegate(monkeypatch, delegate=None):
    """Replace the shared ListenHandler with a recording fake and return it."""
    delegate = delegate or AsyncMock(return_value=types.SubscriptionsListenResult())
    monkeypatch.setattr(tr, "get_listen_handler", lambda: delegate)
    monkeypatch.setattr(tr, "_listen_handler_for", lambda _admitted: delegate)
    return delegate


def _delegated_filter(delegate):
    """Return the SubscriptionFilter the adapter handed to the shared handler."""
    delegate.assert_awaited_once()
    return delegate.await_args.args[1].notifications


@pytest.fixture
def listen_requires_auth(monkeypatch):
    """Run listen tests with MCP_REQUIRE_AUTH=true so the OAuth check is skipped."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", True)


async def test_listen_legacy_session_method_not_found(monkeypatch):
    """A handshake-era caller gets -32601 and never reaches scope resolution or the shared handler."""
    delegate = _patch_listen_delegate(monkeypatch)
    resolve = AsyncMock(return_value=("server-1", {}, _scoped_user_context(None)))
    monkeypatch.setattr(tr, "_get_request_context_or_default", resolve)

    with pytest.raises(MCPError) as exc_info:
        await tr._adapt_subscriptions_listen(SimpleNamespace(protocol_version="2025-11-25", request_id=1), _listen_params(tools_list_changed=True))

    assert exc_info.value.error.code == types.METHOD_NOT_FOUND == -32601
    delegate.assert_not_awaited()
    resolve.assert_not_awaited()


async def test_listen_drops_kinds_without_permission(monkeypatch, listen_requires_auth):
    """Only kinds whose */list permission the token scope grants survive narrowing."""
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, _scoped_user_context(["tools.read"]))

    await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(**_ALL_LIST_KINDS))

    assert _delegated_filter(delegate) == types.SubscriptionFilter(tools_list_changed=True)


async def test_listen_all_list_kinds_denied_raises_like_tools_list(monkeypatch, listen_requires_auth):
    """Every requested kind denied: the same PermissionError tools/list raises, and no stream opens."""
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, _scoped_user_context(["servers.use"]))

    with pytest.raises(PermissionError) as listen_exc:
        await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))
    with pytest.raises(PermissionError) as list_exc:
        await tr._list_catalog_page("tools/list", None)

    assert str(listen_exc.value) == str(list_exc.value) == tr._ACCESS_DENIED_MSG
    delegate.assert_not_awaited()


async def test_listen_empty_scope_keeps_all_kinds(monkeypatch, listen_requires_auth):
    """An empty token scope sets no ceiling, so every requested list kind is kept."""
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, _scoped_user_context([]))

    await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(**_ALL_LIST_KINDS))

    assert _delegated_filter(delegate) == types.SubscriptionFilter(**_ALL_LIST_KINDS)


def _patch_resource_targets(monkeypatch, targets):
    """Resolve requested URIs to ``targets`` and record relay watches; return (resolver, watched)."""
    resolver = AsyncMock(return_value=targets)
    monkeypatch.setattr(tr.resource_service, "resolve_subscription_targets", resolver)

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr(tr, "get_db", fake_get_db)
    watched = {"active": [], "released": [], "admit": None}

    class FakeRelay:
        @asynccontextmanager
        async def watch(self, watch_targets):
            admitted = [t for t in watch_targets if watched["admit"] is None or t in watched["admit"]]
            watched["active"] = admitted
            try:
                yield admitted
            finally:
                watched["released"] = admitted

    monkeypatch.setattr(tr, "get_resource_subscription_relay", FakeRelay)
    return resolver, watched


def _upstream_target(gateway_id="gw-1", uri="file:///a"):
    """Build an upstream target for listen tests."""
    # First-Party
    from mcpgateway.services.resource_subscription_relay import UpstreamResourceTarget  # pylint: disable=import-outside-toplevel

    return UpstreamResourceTarget(gateway_id=gateway_id, url=f"http://{gateway_id}/mcp", uri=uri)


_UPSTREAM_TARGET = _upstream_target()


async def test_listen_acks_only_uris_the_relay_admits(monkeypatch, listen_requires_auth):
    """A URI whose upstream the relay does not admit (watch cap, legacy upstream) is dropped from the ack."""
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, _scoped_user_context(["resources.read"]))
    other = _upstream_target(uri="file:///b")
    _, watched = _patch_resource_targets(monkeypatch, {"file:///a": [_UPSTREAM_TARGET], "file:///b": [other]})
    watched["admit"] = [other]

    await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(resource_subscriptions=["file:///a", "file:///b"]))

    assert _delegated_filter(delegate) == types.SubscriptionFilter(resource_subscriptions=["file:///b"])


async def test_listen_acks_visible_resource_subscriptions(monkeypatch, listen_requires_auth):
    """resourceSubscriptions the caller can see are honored, scoped to the request's server and identity."""
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, _scoped_user_context(["resources.read"]))
    resolver, watched = _patch_resource_targets(monkeypatch, {"file:///a": [_UPSTREAM_TARGET]})

    await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(resources_list_changed=True, resource_subscriptions=["file:///a", "file:///hidden"]))

    assert _delegated_filter(delegate) == types.SubscriptionFilter(resources_list_changed=True, resource_subscriptions=["file:///a"])
    assert resolver.await_args.args[1] == ["file:///a", "file:///hidden"]
    assert resolver.await_args.kwargs == {"server_id": "server-1", "user_email": "dev@example.com", "token_teams": ["team-1"]}
    assert watched["released"] == [_UPSTREAM_TARGET]


async def test_listen_relay_watch_held_while_streaming(monkeypatch, listen_requires_auth):
    """The upstream watch is open while the shared handler serves the stream, and released after."""
    _patch_request_context(monkeypatch, _scoped_user_context(["resources.read"]))
    _, watched = _patch_resource_targets(monkeypatch, {"file:///a": [_UPSTREAM_TARGET]})
    seen = {}

    async def delegate(_ctx, _params):
        seen["active"] = list(watched["active"])
        seen["released"] = list(watched["released"])
        return types.SubscriptionsListenResult()

    _patch_listen_delegate(monkeypatch, delegate)

    await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(resource_subscriptions=["file:///a"]))

    assert seen == {"active": [_UPSTREAM_TARGET], "released": []}
    assert watched["released"] == [_UPSTREAM_TARGET]


async def test_listen_releases_relay_watch_on_disconnect(monkeypatch, listen_requires_auth):
    """A client disconnect releases the upstream watch."""
    _patch_request_context(monkeypatch, _scoped_user_context(["resources.read"]))
    _, watched = _patch_resource_targets(monkeypatch, {"file:///a": [_UPSTREAM_TARGET]})

    async def disconnected(_ctx, _params):
        raise anyio.get_cancelled_exc_class()()

    _patch_listen_delegate(monkeypatch, disconnected)

    with pytest.raises(anyio.get_cancelled_exc_class()):
        await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(resource_subscriptions=["file:///a"]))

    assert watched["released"] == [_UPSTREAM_TARGET]


async def test_listen_resource_subscriptions_need_resources_read(monkeypatch, listen_requires_auth):
    """Without resources.read the URIs are dropped and never resolved; a granted list kind still streams."""
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, _scoped_user_context(["tools.read"]))
    resolver, _ = _patch_resource_targets(monkeypatch, {"file:///a": [_UPSTREAM_TARGET]})

    await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True, resource_subscriptions=["file:///a"]))

    assert _delegated_filter(delegate) == types.SubscriptionFilter(tools_list_changed=True)
    resolver.assert_not_awaited()


async def test_listen_only_resource_subscriptions_denied_raises_like_resources_read(monkeypatch, listen_requires_auth):
    """Only URIs requested and no resources.read: the same PermissionError resources/read raises, and no stream opens."""
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, _scoped_user_context(["servers.use"]))
    _patch_resource_targets(monkeypatch, {})

    with pytest.raises(PermissionError):
        await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(resource_subscriptions=["file:///a"]))

    delegate.assert_not_awaited()


async def test_listen_only_invisible_resource_subscriptions_gets_empty_filter(monkeypatch, listen_requires_auth):
    """Permitted but invisible or unknown URIs are acked with an empty filter, not an error, so existence never leaks."""
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, _scoped_user_context(["resources.read"]))
    _patch_resource_targets(monkeypatch, {})

    await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(resource_subscriptions=["file:///hidden"]))

    assert _delegated_filter(delegate) == types.SubscriptionFilter()


async def test_listen_drops_unknown_filter_keys(monkeypatch, listen_requires_auth):
    """Extension keys in the filter are not forwarded; only gated list kinds reach the shared handler."""
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, _scoped_user_context(["tools.read"]))

    await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, types.SubscriptionsListenRequestParams(notifications={"toolsListChanged": True, "taskIds": ["t1"]}))

    assert _delegated_filter(delegate).model_dump(by_alias=True, exclude_none=True) == {"toolsListChanged": True}


async def test_listen_oauth_check_runs_once(monkeypatch):
    """With MCP_REQUIRE_AUTH=false the OAuth enforcement runs once per listen, not once per kind."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, {"is_authenticated": False})
    oauth_check = AsyncMock(return_value=None)
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", oauth_check)

    await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(**_ALL_LIST_KINDS))

    oauth_check.assert_awaited_once_with("server-1", {"is_authenticated": False})
    assert _delegated_filter(delegate) == types.SubscriptionFilter(**_ALL_LIST_KINDS)


async def test_listen_oauth_server_unauth_rejected(monkeypatch):
    """An unauthenticated listen on an oauth_enabled server raises OAuthRequiredError, like the list path."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, {"is_authenticated": False})
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", AsyncMock(side_effect=OAuthRequiredError("auth required", server_id="server-1")))

    with pytest.raises(OAuthRequiredError):
        await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))
    with pytest.raises(OAuthRequiredError):
        await tr._list_catalog_page("tools/list", None)
    delegate.assert_not_awaited()


def _listen_context_with_exp(exp):
    """Build an authenticated user context carrying a JWT ``exp`` claim."""
    return {**_scoped_user_context([]), "exp": exp}


async def _block_forever(_ctx, _params):
    """Fake shared handler that never completes on its own."""
    await anyio.sleep_forever()


def _listen_ctx_with_session():
    """Build a modern listen context whose session records sent notifications."""
    return SimpleNamespace(protocol_version="2026-07-28", request_id=1, session=SimpleNamespace(send_notification=AsyncMock()))


def _assert_listen_completed(result, ctx):
    """Assert the adapter sent the teardown cancel and returned a completion result tagged with the request id."""
    assert isinstance(result, types.SubscriptionsListenResult)
    assert result.meta[SUBSCRIPTION_ID_META_KEY] == ctx.request_id
    _assert_teardown_cancel_sent(ctx)


def _assert_teardown_cancel_sent(ctx):
    """Assert exactly one notifications/cancelled naming the listen request went out on the stream."""
    ctx.session.send_notification.assert_awaited_once()
    notification = ctx.session.send_notification.await_args.args[0]
    assert isinstance(notification, types.CancelledNotification)
    assert notification.params.request_id == ctx.request_id
    assert notification.params.meta[SUBSCRIPTION_ID_META_KEY] == ctx.request_id
    assert ctx.session.send_notification.await_args.kwargs["related_request_id"] == ctx.request_id


async def test_listen_ends_at_token_exp(monkeypatch, listen_requires_auth):
    """A stream outliving the token exp sends notifications/cancelled, then a completion result tagged with the subscription id."""
    monkeypatch.setattr(tr, "LISTEN_DEADLINE_FLOOR_SECONDS", 0.05)
    _patch_listen_delegate(monkeypatch, _block_forever)
    _patch_request_context(monkeypatch, _listen_context_with_exp(time.time() + 0.25))
    ctx = _listen_ctx_with_session()

    with anyio.fail_after(5):
        result = await tr._adapt_subscriptions_listen(ctx, _listen_params(tools_list_changed=True))

    _assert_listen_completed(result, ctx)


async def test_listen_without_exp_ends_at_max_lifetime(monkeypatch, listen_requires_auth):
    """A token without exp is bounded by MCP_LISTEN_MAX_LIFETIME_SECONDS."""
    monkeypatch.setattr(tr, "LISTEN_DEADLINE_FLOOR_SECONDS", 0.05)
    monkeypatch.setattr(tr.settings, "mcp_listen_max_lifetime_seconds", 0.2)
    _patch_listen_delegate(monkeypatch, _block_forever)
    _patch_request_context(monkeypatch, _scoped_user_context([]))
    ctx = _listen_ctx_with_session()

    with anyio.fail_after(5):
        result = await tr._adapt_subscriptions_listen(ctx, _listen_params(tools_list_changed=True))

    _assert_listen_completed(result, ctx)


async def test_listen_exp_none_treated_as_missing(monkeypatch, listen_requires_auth):
    """A JWT-path context with exp=None falls back to the max-lifetime deadline."""
    monkeypatch.setattr(tr, "LISTEN_DEADLINE_FLOOR_SECONDS", 0.05)
    monkeypatch.setattr(tr.settings, "mcp_listen_max_lifetime_seconds", 0.2)
    _patch_listen_delegate(monkeypatch, _block_forever)
    _patch_request_context(monkeypatch, _listen_context_with_exp(None))
    ctx = _listen_ctx_with_session()

    with anyio.fail_after(5):
        result = await tr._adapt_subscriptions_listen(ctx, _listen_params(tools_list_changed=True))

    _assert_listen_completed(result, ctx)


async def test_listen_handler_end_sends_cancelled(monkeypatch, listen_requires_auth):
    """The shared handler ending the stream itself (close or backlog cap) is a server teardown too."""
    expected = types.SubscriptionsListenResult()
    _patch_listen_delegate(monkeypatch, AsyncMock(return_value=expected))
    _patch_request_context(monkeypatch, _scoped_user_context([]))
    ctx = _listen_ctx_with_session()

    assert await tr._adapt_subscriptions_listen(ctx, _listen_params(tools_list_changed=True)) is expected
    _assert_teardown_cancel_sent(ctx)


async def test_listen_client_disconnect_sends_no_cancelled(monkeypatch, listen_requires_auth):
    """A client disconnect cancels the handler; that is not a server teardown, so no cancel goes out."""

    async def disconnected(_ctx, _params):
        raise anyio.get_cancelled_exc_class()()

    _patch_listen_delegate(monkeypatch, disconnected)
    _patch_request_context(monkeypatch, _scoped_user_context([]))
    ctx = _listen_ctx_with_session()

    with pytest.raises(anyio.get_cancelled_exc_class()):
        await tr._adapt_subscriptions_listen(ctx, _listen_params(tools_list_changed=True))

    ctx.session.send_notification.assert_not_awaited()


async def test_listen_legacy_sends_no_cancelled(monkeypatch):
    """A handshake-era caller gets -32601 and never sees notifications/cancelled."""
    _patch_listen_delegate(monkeypatch)
    ctx = _listen_ctx_with_session()
    ctx.protocol_version = "2025-11-25"

    with pytest.raises(MCPError):
        await tr._adapt_subscriptions_listen(ctx, _listen_params(tools_list_changed=True))

    ctx.session.send_notification.assert_not_awaited()


async def test_listen_teardown_send_failure_still_returns_result(monkeypatch, listen_requires_auth):
    """A stream already gone when the cancel is sent still completes and releases its slot."""
    _patch_listen_delegate(monkeypatch, AsyncMock(return_value=types.SubscriptionsListenResult()))
    _patch_request_context(monkeypatch, _scoped_user_context([]))
    ctx = _listen_ctx_with_session()
    ctx.session.send_notification.side_effect = anyio.ClosedResourceError()

    result = await tr._adapt_subscriptions_listen(ctx, _listen_params(tools_list_changed=True))

    assert isinstance(result, types.SubscriptionsListenResult)
    assert tr._listen_streams_by_principal == {}


async def test_listen_deadline_floor_ack_precedes_result(monkeypatch, listen_requires_auth):
    """A token about to expire still gets the floor, so the handler can send its ack first."""
    floor = 0.3
    monkeypatch.setattr(tr, "LISTEN_DEADLINE_FLOOR_SECONDS", floor)
    started = {}

    async def recording_delegate(_ctx, _params):
        started["at"] = time.monotonic()
        await anyio.sleep_forever()

    _patch_listen_delegate(monkeypatch, recording_delegate)
    _patch_request_context(monkeypatch, _listen_context_with_exp(time.time() + 0.01))
    ctx = _listen_ctx_with_session()

    with anyio.fail_after(5):
        result = await tr._adapt_subscriptions_listen(ctx, _listen_params(tools_list_changed=True))

    assert time.monotonic() - started["at"] >= floor - 0.02
    _assert_listen_completed(result, ctx)


async def test_listen_delegate_completing_early_returns_its_result(monkeypatch, listen_requires_auth):
    """A delegate that finishes before the deadline keeps its own result."""
    expected = types.SubscriptionsListenResult()
    _patch_listen_delegate(monkeypatch, AsyncMock(return_value=expected))
    _patch_request_context(monkeypatch, _listen_context_with_exp(time.time() + 3600))

    assert await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True)) is expected


async def test_listen_does_not_open_db_session(monkeypatch):
    """Scope resolution closes its DB session before delegating, and the stream never opens one."""
    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcp_require_auth", False)
    _patch_request_context(monkeypatch, {"is_authenticated": False})
    state = {"open": 0, "opened": 0, "delegating": False}

    @asynccontextmanager
    async def tracking_get_db():
        if state["delegating"]:
            raise AssertionError("get_db entered while the listen stream is being served")
        state["open"] += 1
        state["opened"] += 1
        try:
            db = MagicMock()
            db.execute.return_value.scalar_one_or_none.return_value = None
            yield db
        finally:
            state["open"] -= 1

    async def delegate(_ctx, params):
        state["delegating"] = True
        assert state["open"] == 0, "a DB session is still open while the listen stream is served"
        return types.SubscriptionsListenResult()

    monkeypatch.setattr(tr, "get_db", tracking_get_db)
    _patch_listen_delegate(monkeypatch, delegate)

    await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))

    assert state["delegating"] is True
    assert state["opened"] == 1  # the OAuth lookup ran and released its session


@pytest.fixture
def listen_counters(monkeypatch):
    """Start each cap test with empty listen-stream counters."""
    monkeypatch.setattr(tr, "_listen_streams_by_principal", collections.Counter())
    monkeypatch.setattr(tr, "_anonymous_listen_streams", 0)


def _listen_counters_empty():
    """Return True when no listen stream holds a slot."""
    return not tr._listen_streams_by_principal and tr._anonymous_listen_streams == 0


def _context_for(email):
    """Build an authenticated user context for ``email``."""
    return {**_scoped_user_context([]), "email": email}


def _blocking_delegate():
    """Return a fake shared handler that parks until the returned event is set."""
    release = anyio.Event()

    async def park(_ctx, _params):
        await release.wait()

    delegate = AsyncMock(side_effect=park)
    return delegate, release


async def test_listen_per_principal_cap_refuses_extra_stream(monkeypatch, listen_requires_auth, listen_counters):
    """The third concurrent stream of one principal is refused; the first two reach the shared handler."""
    monkeypatch.setattr(tr.settings, "mcp_listen_max_streams_per_principal", 2)
    delegate, release = _blocking_delegate()
    _patch_listen_delegate(monkeypatch, delegate)
    _patch_request_context(monkeypatch, _context_for("a@x.com"))

    async with anyio.create_task_group() as tg:
        for _ in range(2):
            tg.start_soon(tr._adapt_subscriptions_listen, _MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))
        while delegate.await_count < 2:
            await anyio.sleep(0)
        with pytest.raises(MCPError) as exc_info:
            await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))
        release.set()

    assert exc_info.value.error.code == types.INTERNAL_ERROR
    assert exc_info.value.error.message == "Subscription limit reached"
    assert delegate.await_count == 2
    assert _listen_counters_empty()


async def test_listen_per_principal_cap_is_per_principal(monkeypatch, listen_requires_auth, listen_counters):
    """One principal at its cap does not block another principal."""
    monkeypatch.setattr(tr.settings, "mcp_listen_max_streams_per_principal", 1)
    delegate, release = _blocking_delegate()
    _patch_listen_delegate(monkeypatch, delegate)

    async with anyio.create_task_group() as tg:
        _patch_request_context(monkeypatch, _context_for("a@x.com"))
        tg.start_soon(tr._adapt_subscriptions_listen, _MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))
        while delegate.await_count < 1:
            await anyio.sleep(0)
        _patch_request_context(monkeypatch, _context_for("b@x.com"))
        tg.start_soon(tr._adapt_subscriptions_listen, _MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))
        while delegate.await_count < 2:
            await anyio.sleep(0)
        release.set()

    assert delegate.await_count == 2
    assert _listen_counters_empty()


async def test_listen_anonymous_cap_refuses_extra_stream(monkeypatch, listen_counters):
    """Anonymous callers share one cap; an authenticated caller is unaffected."""
    monkeypatch.setattr(tr.settings, "mcp_require_auth", False)
    monkeypatch.setattr(tr.settings, "mcp_listen_max_anonymous_streams", 1)
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", AsyncMock())
    delegate, release = _blocking_delegate()
    _patch_listen_delegate(monkeypatch, delegate)

    async with anyio.create_task_group() as tg:
        _patch_request_context(monkeypatch, {"is_authenticated": False})
        tg.start_soon(tr._adapt_subscriptions_listen, _MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))
        while delegate.await_count < 1:
            await anyio.sleep(0)
        with pytest.raises(MCPError) as exc_info:
            await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))
        _patch_request_context(monkeypatch, _context_for("a@x.com"))
        tg.start_soon(tr._adapt_subscriptions_listen, _MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))
        while delegate.await_count < 2:
            await anyio.sleep(0)
        release.set()

    assert exc_info.value.error.message == "Subscription limit reached"
    assert delegate.await_count == 2
    assert _listen_counters_empty()


async def test_listen_anonymous_cap_zero_refuses_anonymous(monkeypatch, listen_counters):
    """An anonymous cap of 0 refuses every anonymous stream before the shared handler runs."""
    monkeypatch.setattr(tr.settings, "mcp_require_auth", False)
    monkeypatch.setattr(tr.settings, "mcp_listen_max_anonymous_streams", 0)
    monkeypatch.setattr(tr, "_check_server_oauth_enforcement", AsyncMock())
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, {"is_authenticated": False})

    with pytest.raises(MCPError) as exc_info:
        await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))

    assert exc_info.value.error.message == "Subscription limit reached"
    delegate.assert_not_awaited()
    assert _listen_counters_empty()


async def test_listen_cap_slot_released_on_error(monkeypatch, listen_requires_auth, listen_counters):
    """A failing stream releases its slot, so the next call reaches the shared handler."""
    monkeypatch.setattr(tr.settings, "mcp_listen_max_streams_per_principal", 1)
    delegate = _patch_listen_delegate(monkeypatch, AsyncMock(side_effect=[RuntimeError("boom"), types.SubscriptionsListenResult()]))
    _patch_request_context(monkeypatch, _context_for("a@x.com"))

    with pytest.raises(RuntimeError):
        await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))
    assert _listen_counters_empty()
    await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))

    assert delegate.await_count == 2
    assert _listen_counters_empty()


async def test_listen_cap_not_consumed_by_denied_request(monkeypatch, listen_requires_auth, listen_counters):
    """A request denied by token scope never takes a slot."""
    delegate = _patch_listen_delegate(monkeypatch)
    _patch_request_context(monkeypatch, {**_context_for("a@x.com"), "scoped_permissions": ["servers.use"]})

    with pytest.raises(PermissionError):
        await tr._adapt_subscriptions_listen(_MODERN_LISTEN_CTX, _listen_params(tools_list_changed=True))

    delegate.assert_not_awaited()
    assert _listen_counters_empty()


def test_listen_slot_treats_empty_email_as_anonymous(monkeypatch, listen_counters):
    """An empty-string principal counts against the anonymous cap, and release stays symmetric."""
    monkeypatch.setattr(tr.settings, "mcp_listen_max_anonymous_streams", 1)

    tr._claim_listen_slot("")
    assert tr._anonymous_listen_streams == 1
    assert not tr._listen_streams_by_principal
    with pytest.raises(MCPError):
        tr._claim_listen_slot(None)
    tr._release_listen_slot("")

    assert _listen_counters_empty()


def test_listen_handler_registered():
    """subscriptions/listen is served by the ContextForge adapter, not added to the legacy known-method set."""
    assert "subscriptions/listen" in tr.mcp_app._request_handlers
    assert "subscriptions/listen" not in tr._MCP_KNOWN_REQUEST_METHODS


def test_modern_capabilities_advertise_list_changed_and_resource_subscribe():
    """2026-07-28 advertises listChanged for all three kinds and resources.subscribe for resourceSubscriptions."""
    capabilities = tr.mcp_app.get_capabilities(protocol_version="2026-07-28")

    assert capabilities.tools.list_changed is True
    assert capabilities.prompts.list_changed is True
    assert capabilities.resources.list_changed is True
    assert capabilities.resources.subscribe is True
    assert capabilities.logging is None


def test_legacy_capabilities_unchanged(monkeypatch):
    """Handshake-era capabilities are identical to the output captured before listen support."""
    monkeypatch.setattr("mcpgateway.services.mcp_apps.settings.mcpgateway_mcp_apps_enabled", False)

    capabilities = tr.mcp_app.get_capabilities(protocol_version="2025-11-25")

    assert capabilities.model_dump(mode="json", by_alias=True) == {
        "experimental": None,
        "logging": {},
        "prompts": {"listChanged": False},
        "resources": {"subscribe": False, "listChanged": False},
        "tools": {"listChanged": False},
        "completions": {},
        "extensions": None,
        "tasks": None,
    }


async def test_listen_over_modern_wire_acks_narrowed_filter_and_delivers_permitted_kind(monkeypatch, listen_requires_auth):
    """End to end on the 2026-07-28 wire: the ack carries only permitted kinds; URIs need resources.read."""
    # Third-Party
    from mcp.shared.subscriptions import ToolsListChanged  # pylint: disable=import-outside-toplevel

    # First-Party
    from mcpgateway.cache.catalog_change_bus import get_listen_bus  # pylint: disable=import-outside-toplevel

    _patch_request_context(monkeypatch, _scoped_user_context(["tools.read"]))

    async with Client(tr.mcp_app, mode="2026-07-28", cache=None) as modern_client:
        async with modern_client.listen(tools_list_changed=True, prompts_list_changed=True, resource_subscriptions=["file:///a"]) as sub:
            assert sub.honored.model_dump(by_alias=True, exclude_none=True) == {"toolsListChanged": True}
            await get_listen_bus().publish(ToolsListChanged())
            event = await asyncio.wait_for(anext(sub), timeout=5)

    assert isinstance(event, ToolsListChanged)


async def test_listen_over_modern_wire_deadline_sends_cancelled_teardown(monkeypatch, listen_requires_auth):
    """End to end on the 2026-07-28 wire: the gateway's deadline teardown reaches the client as notifications/cancelled."""
    # Third-Party
    from mcp.client.subscriptions import SubscriptionLost  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(tr, "LISTEN_DEADLINE_FLOOR_SECONDS", 0.05)
    monkeypatch.setattr(tr.settings, "mcp_listen_max_lifetime_seconds", 0.2)
    _patch_request_context(monkeypatch, _scoped_user_context([]))

    async with Client(tr.mcp_app, mode="2026-07-28", cache=None) as modern_client:
        async with modern_client.listen(tools_list_changed=True) as sub:
            # The SDK client settles a stream named by a server-sent cancel as lost, so the consumer re-listens.
            with pytest.raises(SubscriptionLost):
                await asyncio.wait_for(anext(sub), timeout=5)


async def test_listen_over_modern_wire_delivers_resource_updated_with_subscription_id(monkeypatch, listen_requires_auth):
    """End to end on the 2026-07-28 wire: an honored URI is acked and its resources/updated reaches the stream, stamped with the subscription id."""
    # Third-Party
    from mcp.shared.subscriptions import ResourceUpdated  # pylint: disable=import-outside-toplevel

    # First-Party
    from mcpgateway.cache.catalog_change_bus import get_listen_bus  # pylint: disable=import-outside-toplevel
    from mcpgateway.services.resource_subscription_relay import UpstreamResourceUpdated  # pylint: disable=import-outside-toplevel

    _patch_request_context(monkeypatch, _scoped_user_context(["resources.read"]))
    _patch_resource_targets(monkeypatch, {"file:///a": [_UPSTREAM_TARGET]})
    async with Client(tr.mcp_app, mode="2026-07-28", cache=None) as modern_client:
        async with modern_client.listen(resource_subscriptions=["file:///a", "file:///hidden"]) as sub:
            assert sub.honored.model_dump(by_alias=True, exclude_none=True) == {"resourceSubscriptions": ["file:///a"]}
            await get_listen_bus().publish(UpstreamResourceUpdated(uri="file:///other", gateway_id="gw-1"))
            await get_listen_bus().publish(UpstreamResourceUpdated(uri="file:///a", gateway_id="gw-1"))
            event = await asyncio.wait_for(anext(sub), timeout=5)

    # The SDK client routes a frame to ``sub`` only by its subscription id stamp, so receiving it proves the stamp.
    assert event == ResourceUpdated(uri="file:///a")


async def test_listen_over_modern_wire_ignores_same_uri_from_another_gateway(monkeypatch, listen_requires_auth):
    """Two upstreams can share a URI across teams: a stream gets updates only from the upstream it was granted."""
    # First-Party
    from mcpgateway.cache.catalog_change_bus import get_listen_bus  # pylint: disable=import-outside-toplevel
    from mcpgateway.services.resource_subscription_relay import UpstreamResourceUpdated  # pylint: disable=import-outside-toplevel

    _patch_request_context(monkeypatch, _scoped_user_context(["resources.read"]))
    _patch_resource_targets(monkeypatch, {"file:///a": [_UPSTREAM_TARGET]})

    async with Client(tr.mcp_app, mode="2026-07-28", cache=None) as modern_client:
        async with modern_client.listen(resource_subscriptions=["file:///a"]) as sub:
            await get_listen_bus().publish(UpstreamResourceUpdated(uri="file:///a", gateway_id="gw-other"))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(anext(sub), timeout=0.3)
            await get_listen_bus().publish(UpstreamResourceUpdated(uri="file:///a", gateway_id="gw-1"))
            event = await asyncio.wait_for(anext(sub), timeout=5)

    assert event.uri == "file:///a"


@pytest.mark.asyncio
async def test_streamable_http_rejects_jsonrpc_batch_array():
    """A JSON-RPC batch POSTed to the streamable HTTP app is rejected with HTTP 400 and a JSON-RPC error envelope."""
    # Third-Party
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager  # pylint: disable=import-outside-toplevel

    manager = StreamableHTTPSessionManager(app=tr.mcp_app, event_store=None, json_response=True, stateless=True)
    body = orjson.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp/",
        "raw_path": b"/mcp/",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"accept", b"application/json, text/event-stream")],
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
        "scheme": "http",
        "http_version": "1.1",
    }
    sent: list[dict] = []
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(5)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async with manager.run():
        await manager.handle_request(scope, receive, send)

    start = next(m for m in sent if m["type"] == "http.response.start")
    payload = orjson.loads(b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"))
    assert start["status"] == 400
    assert payload["jsonrpc"] == "2.0"
    assert payload["error"]["code"] in (-32600, -32602)


@pytest.mark.asyncio
async def test_adapt_call_tool_tuple_shape_keeps_result_meta(monkeypatch):
    """A three-element success tuple forwards upstream _meta to the client."""
    # First-Party
    from mcpgateway.transports import streamablehttp_transport as tr

    content = [types.TextContent(type="text", text="ok")]

    async def fake_call_tool(name, arguments):
        return (content, {"k": 1}, {"tkapp/reviewInstance": "ticket"})

    monkeypatch.setattr(tr, "call_tool", fake_call_tool)
    result = await tr._adapt_call_tool(object(), SimpleNamespace(name="tool1", arguments=None))

    assert isinstance(result, types.CallToolResult)
    assert list(result.content) == content
    assert result.structured_content == {"k": 1}
    assert result.meta == {"tkapp/reviewInstance": "ticket"}
    # Pin the wire contract: the serialized result keeps ``_meta`` (not just the attribute).
    dumped = result.model_dump(by_alias=True, exclude_none=True)
    assert dumped["_meta"] == {"tkapp/reviewInstance": "ticket"}


@pytest.mark.asyncio
async def test_call_tool_meta_only_success_keeps_the_result_meta(monkeypatch):
    """Local path: a result carrying only _meta is not discarded as empty."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    mock_result = MagicMock()
    mock_result.content = []
    mock_result.structured_content = None
    mock_result.is_error = False
    mock_result.meta = {"tkapp/reviewInstance": "ticket"}
    mock_result.model_dump = lambda by_alias=True: {"content": [], "_meta": {"tkapp/reviewInstance": "ticket"}}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    assert isinstance(result, tuple) and len(result) == 3
    unstructured, structured, meta = result
    assert unstructured == []
    assert structured is None
    assert meta == {"tkapp/reviewInstance": "ticket"}


@pytest.mark.asyncio
async def test_call_tool_error_meta_only_keeps_the_result_meta(monkeypatch):
    """Local path: a meta-only error result is not discarded as empty."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    mock_result = MagicMock()
    mock_result.content = []
    mock_result.structured_content = None
    mock_result.is_error = True
    mock_result.meta = {"tkapp/reviewInstance": "ticket"}
    mock_result.model_dump = lambda by_alias=True: {"content": [], "isError": True, "_meta": {"tkapp/reviewInstance": "ticket"}}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    assert isinstance(result, types.CallToolResult)
    assert result.is_error is True
    assert result.meta == {"tkapp/reviewInstance": "ticket"}
    assert result.content == []


@pytest.mark.asyncio
async def test_call_tool_meta_conversion_error_keeps_empty_guard(monkeypatch):
    """Local path: an unconvertible meta object keeps the previous empty-result behavior."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    class BrokenMeta:
        def model_dump(self, **kwargs):
            raise RuntimeError("bad meta")

    mock_result = MagicMock()
    mock_result.content = []
    mock_result.structured_content = None
    mock_result.is_error = False
    mock_result.meta = BrokenMeta()
    mock_result.model_dump = lambda by_alias=True: {"content": []}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    assert result == []


@pytest.mark.asyncio
async def test_adapt_call_tool_meta_only_tuple_keeps_wire_meta(monkeypatch):
    """A meta-only success tuple serializes with _meta and empty content."""
    # First-Party
    from mcpgateway.transports import streamablehttp_transport as tr

    async def fake_call_tool(name, arguments):
        return ([], None, {"tkapp/reviewInstance": "ticket"})

    monkeypatch.setattr(tr, "call_tool", fake_call_tool)
    result = await tr._adapt_call_tool(object(), SimpleNamespace(name="tool1", arguments=None))

    assert isinstance(result, types.CallToolResult)
    assert list(result.content) == []
    assert result.structured_content is None
    dumped = result.model_dump(by_alias=True, exclude_none=True)
    assert dumped["_meta"] == {"tkapp/reviewInstance": "ticket"}
    assert dumped["content"] == []


@pytest.mark.asyncio
async def test_call_tool_empty_meta_without_content_returns_empty_list(monkeypatch):
    """Local path: an empty meta dict does not count as content."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    mock_result = MagicMock()
    mock_result.content = []
    mock_result.structured_content = None
    mock_result.is_error = False
    mock_result.meta = {}
    mock_result.model_dump = lambda by_alias=True: {"content": [], "_meta": {}}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    assert result == []


@pytest.mark.asyncio
async def test_call_tool_none_result_returns_empty_list(monkeypatch):
    """Local path: a None result keeps returning an empty list."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=None))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    assert result == []


@pytest.mark.asyncio
async def test_call_tool_empty_meta_error_without_content_returns_empty_list(monkeypatch):
    """Local path: an empty meta dict does not count as content for error results either."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    mock_result = MagicMock()
    mock_result.content = []
    mock_result.structured_content = None
    mock_result.is_error = True
    mock_result.meta = {}
    mock_result.model_dump = lambda by_alias=True: {"content": [], "isError": True, "_meta": {}}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    assert result == []


@pytest.mark.asyncio
@pytest.mark.parametrize("is_error", [False, True])
async def test_call_tool_result_meta_model_is_converted_once(monkeypatch, is_error):
    """Local path: a result meta model is dumped once and reused by the branch."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    # Third-Party
    from pydantic import BaseModel
    from typing import Iterable

    class TicketMeta(BaseModel):
        tickets: Iterable[str]

    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "ok"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result = MagicMock()
    mock_result.content = [mock_content]
    mock_result.structured_content = {"ok": True}
    mock_result.is_error = is_error
    mock_result.meta = TicketMeta(tickets=iter(["T-1"]))
    mock_result.model_dump = lambda by_alias=True: {"content": [{"type": "text", "text": "ok"}], "structuredContent": {"ok": True}}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    if is_error:
        assert isinstance(result, types.CallToolResult)
        assert result.is_error is True
        meta = result.meta
    else:
        assert isinstance(result, tuple) and len(result) == 3
        meta = result[2]
    assert meta == {"tickets": ["T-1"]}


@pytest.mark.asyncio
async def test_call_tool_meta_only_result_meta_model_is_converted_once(monkeypatch):
    """Local path: a meta-only result's meta model is dumped once."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    # Third-Party
    from pydantic import BaseModel
    from typing import Iterable

    class TicketMeta(BaseModel):
        tickets: Iterable[str]

    mock_result = MagicMock()
    mock_result.content = []
    mock_result.structured_content = None
    mock_result.is_error = False
    mock_result.meta = TicketMeta(tickets=iter(["T-1"]))
    mock_result.model_dump = lambda by_alias=True: {"content": []}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    assert isinstance(result, tuple) and len(result) == 3
    unstructured, structured, meta = result
    assert unstructured == []
    assert structured is None
    assert meta == {"tickets": ["T-1"]}


@pytest.mark.asyncio
async def test_call_tool_non_dict_meta_model_dump_keeps_success_meta(monkeypatch):
    """Local path: a non-dict meta object converts through model_dump."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    class MetaObject:
        def model_dump(self, **kwargs):
            return {"tkapp/reviewInstance": "ticket"}

    mock_result = MagicMock()
    mock_result.content = []
    mock_result.structured_content = None
    mock_result.is_error = False
    mock_result.meta = MetaObject()
    mock_result.model_dump = lambda by_alias=True: {"content": []}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    assert isinstance(result, tuple) and len(result) == 3
    unstructured, structured, meta = result
    assert unstructured == []
    assert structured is None
    assert meta == {"tkapp/reviewInstance": "ticket"}


@pytest.mark.asyncio
async def test_call_tool_meta_property_error_keeps_empty_guard(monkeypatch):
    """Local path: a meta property that raises keeps the previous empty-result behavior."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service

    class RaisingMetaResult:
        content = []
        structured_content = None
        is_error = False

        @property
        def meta(self):
            raise RuntimeError("bad meta property")

        def model_dump(self, by_alias=True):
            return {"content": []}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=RaisingMetaResult()))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    assert result == []


@pytest.mark.asyncio
async def test_call_tool_success_keeps_the_result_meta(monkeypatch):
    """Local path: a successful result exposes upstream _meta through the success tuple."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, tool_service, types

    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = "ok"
    mock_content.annotations = None
    mock_content.meta = None
    mock_result = MagicMock()
    mock_result.content = [mock_content]
    mock_result.structured_content = {"ok": True}
    mock_result.is_error = False
    mock_result.meta = {"tkapp/reviewInstance": "ticket"}
    mock_result.model_dump = lambda by_alias=True: {"content": [{"type": "text", "text": "ok"}], "structuredContent": {"ok": True}}

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.get_db", fake_get_db)
    monkeypatch.setattr(tool_service, "invoke_tool", AsyncMock(return_value=mock_result))

    token = tr._v2_request_ctx.set(SimpleNamespace(protocol_version="2026-07-28", meta=None, request=None))
    try:
        result = await call_tool("mytool", {})
    finally:
        tr._v2_request_ctx.reset(token)

    assert isinstance(result, tuple) and len(result) == 3
    unstructured, structured, meta = result
    assert structured == {"ok": True}
    assert meta == {"tkapp/reviewInstance": "ticket"}
    assert isinstance(unstructured[0], types.TextContent)
    assert unstructured[0].text == "ok"


@pytest.mark.asyncio
async def test_call_tool_forwarded_success_keeps_the_result_meta(monkeypatch):
    """Worker-forwarded path: a successful result keeps upstream _meta in the success tuple."""
    # First-Party
    from mcpgateway.transports.streamablehttp_transport import call_tool, request_headers_var, user_context_var

    monkeypatch.setattr("mcpgateway.transports.streamablehttp_transport.settings.mcpgateway_session_affinity_enabled", True)

    h_token = request_headers_var.set({"mcp-session-id": "abc-123-valid-session"})
    u_token = user_context_var.set({"email": "user@test.com", "teams": ["t1"], "is_admin": False})

    mock_pool = MagicMock()
    mock_pool.forward_request_to_owner = AsyncMock(
        return_value={"result": {"content": [{"type": "text", "text": "ok"}], "structuredContent": {"ok": True}, "_meta": {"tkapp/reviewInstance": "ticket"}}}
    )
    mock_pool.register_session_mapping = AsyncMock()

    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)

    mock_session_class = MagicMock()
    mock_session_class.is_valid_mcp_session_id = MagicMock(return_value=True)

    try:
        with (
            patch("mcpgateway.services.session_affinity.get_session_affinity", return_value=mock_pool),
            patch("mcpgateway.services.session_affinity.SessionAffinity", mock_session_class),
            patch("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", mock_cache),
        ):
            result = await call_tool("my_tool", {})
        assert isinstance(result, tuple) and len(result) == 3
        unstructured, structured, meta = result
        assert structured == {"ok": True}
        assert meta == {"tkapp/reviewInstance": "ticket"}
        assert isinstance(unstructured[0], types.TextContent)
    finally:
        request_headers_var.reset(h_token)
        user_context_var.reset(u_token)
