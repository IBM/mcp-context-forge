# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/transports/test_root_mcp_server_scoped_token.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Regression tests for server-scoped tokens on the root ``/mcp`` transport.

A token with ``scopes.server_id = S`` must be limited to server ``S`` on every
catalog handler, whether the request path carries a server id or not.
"""

# Future
from __future__ import annotations

# Standard
from contextlib import asynccontextmanager, contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

# Third-Party
import pytest

# First-Party
from mcpgateway.transports import streamablehttp_transport as tr

SCOPED_SERVER = "server-s"
OTHER_SERVER = "server-s2"

# handler name, service attribute, server-scoped method, global method, global return value
HANDLERS = [
    ("list_tools", "tool_service", "list_server_tools", "list_tools", ([], None)),
    ("list_resources", "resource_service", "list_server_resources", "list_resources", ([], None)),
    ("list_prompts", "prompt_service", "list_server_prompts", "list_prompts", ([], None)),
]


@contextmanager
def request_context(path_server_id, user_context):
    """Set the ContextVars that the transport reads for the current request.

    Args:
        path_server_id: Server id taken from the request path, if any.
        user_context: Authenticated user context for the request.

    Yields:
        None while the ContextVars are set.
    """
    server_token = tr.server_id_var.set(path_server_id)
    user_token = tr.user_context_var.set(user_context)
    try:
        yield
    finally:
        tr.user_context_var.reset(user_token)
        tr.server_id_var.reset(server_token)


@pytest.fixture
def stub_services(monkeypatch):
    """Replace the DB session and catalog services with recording stubs.

    Args:
        monkeypatch: pytest monkeypatch fixture.

    Returns:
        Mapping of service attribute name to its server-scoped and global mocks.
    """

    @asynccontextmanager
    async def fake_get_db():
        yield MagicMock()

    monkeypatch.setattr(tr, "get_db", fake_get_db)
    monkeypatch.setattr(tr.settings, "mcp_require_auth", True)

    mocks = {}
    for _, service_attr, scoped_method, global_method, global_result in HANDLERS:
        service = getattr(tr, service_attr)
        scoped_mock = AsyncMock(return_value=[])
        global_mock = AsyncMock(return_value=global_result)
        monkeypatch.setattr(service, scoped_method, scoped_mock)
        monkeypatch.setattr(service, global_method, global_mock)
        mocks[service_attr] = (scoped_mock, global_mock)
    return mocks


def _user_context(**extra: Any) -> dict[str, Any]:
    """Return a mock authenticated user context with optional extra claims."""
    return {"is_authenticated": True, "email": "user@example.com", "teams": ["team-a"], **extra}


@pytest.mark.asyncio
@pytest.mark.parametrize("path_server_id", [None, "", "default_server_id"])
@pytest.mark.parametrize("handler_name, service_attr, _scoped, _global, _result", HANDLERS)
async def test_root_mcp_scoped_token_uses_token_server(stub_services, handler_name, service_attr, _scoped, _global, _result, path_server_id):
    """Root /mcp with a server-scoped token lists only the scoped server's catalog."""
    with request_context(path_server_id, _user_context(scoped_server_id=SCOPED_SERVER)):
        await getattr(tr, handler_name)()

    scoped_mock, global_mock = stub_services[service_attr]
    scoped_mock.assert_awaited_once()
    assert scoped_mock.await_args.args[1] == SCOPED_SERVER
    global_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("handler_name, service_attr, _scoped, _global, _result", HANDLERS)
async def test_root_mcp_unscoped_token_keeps_global_catalog(stub_services, handler_name, service_attr, _scoped, _global, _result):
    """Root /mcp without a server scope still lists the global catalog."""
    with request_context(None, _user_context()):
        await getattr(tr, handler_name)()

    scoped_mock, global_mock = stub_services[service_attr]
    global_mock.assert_awaited_once()
    scoped_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("handler_name, service_attr, _scoped, _global, _result", HANDLERS)
async def test_server_path_matching_token_scope_is_allowed(stub_services, handler_name, service_attr, _scoped, _global, _result):
    """A server path equal to the token's server keeps working."""
    with request_context(SCOPED_SERVER, _user_context(scoped_server_id=SCOPED_SERVER)):
        await getattr(tr, handler_name)()

    scoped_mock, _ = stub_services[service_attr]
    assert scoped_mock.await_args.args[1] == SCOPED_SERVER


@pytest.mark.asyncio
@pytest.mark.parametrize("handler_name, service_attr, _scoped, _global, _result", HANDLERS)
async def test_server_path_outside_token_scope_is_denied(stub_services, handler_name, service_attr, _scoped, _global, _result):
    """A server path other than the token's server is denied before any service call."""
    with request_context(OTHER_SERVER, _user_context(scoped_server_id=SCOPED_SERVER)):
        with pytest.raises(PermissionError):
            await getattr(tr, handler_name)()

    scoped_mock, global_mock = stub_services[service_attr]
    scoped_mock.assert_not_awaited()
    global_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_request_context_resolves_scoped_server_for_every_handler():
    """Handlers such as call_tool, read_resource and get_prompt share this context resolver, so root /mcp resolves the token's server."""
    with request_context(None, _user_context(scoped_server_id=SCOPED_SERVER)):
        server_id, _, user_context = await tr._get_request_context_or_default()

    assert server_id == SCOPED_SERVER
    assert user_context["scoped_server_id"] == SCOPED_SERVER


@pytest.mark.asyncio
async def test_request_context_denies_invalid_server_scope():
    """An invalid or malformed server_id scope causes request context resolution to fail closed."""
    with request_context(None, _user_context(scoped_server_id="__INVALID_SERVER_SCOPE_DENIED__")):
        with pytest.raises(PermissionError):
            await tr._get_request_context_or_default()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scopes", "expected"),
    [
        ({"server_id": SCOPED_SERVER, "permissions": ["tools.read"]}, SCOPED_SERVER),
        ({"permissions": ["tools.read"]}, None),
        ({"server_id": None, "permissions": ["*"]}, None),
        ({"server_id": None}, None),
        ({"server_id": ""}, "__INVALID_SERVER_SCOPE_DENIED__"),
        ({"server_id": 123}, "__INVALID_SERVER_SCOPE_DENIED__"),
        ("not-a-dict", None),
    ],
)
async def test_normalize_jwt_payload_carries_scoped_server_id(monkeypatch, scopes, expected):
    """The stateful re-authentication path keeps scopes.server_id in the user context."""
    auth_cache = MagicMock()
    auth_cache.get_auth_context = AsyncMock(return_value=None)
    auth_cache.get_team_membership_valid_sync.return_value = True
    monkeypatch.setattr("mcpgateway.cache.auth_cache.get_auth_cache", lambda: auth_cache)
    monkeypatch.setattr(tr.settings, "auth_cache_enabled", True)
    monkeypatch.setattr(tr.settings, "auth_cache_batch_queries", False)
    monkeypatch.setattr("mcpgateway.auth.normalize_token_teams", lambda payload: ["team-a"])

    result = await tr._normalize_jwt_payload({"sub": "user@example.com", "token_use": "api", "teams": ["team-a"], "scopes": scopes})

    assert result.get("scoped_server_id") == expected
