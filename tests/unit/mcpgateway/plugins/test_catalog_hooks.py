# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/plugins/test_catalog_hooks.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Verify the catalog_list_post hook registration and the legacy list_tools path.
"""

# Standard
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

# Third-Party
from cpex.framework import PluginResult
from cpex.framework.hooks.registry import get_hook_registry
import mcp_types as types
import pytest

# First-Party
from mcpgateway.plugins import catalog_hooks
from mcpgateway.plugins.policy import HOOK_PAYLOAD_POLICIES


def test_hook_is_registered_with_payload_and_policy():
    registry = get_hook_registry()

    assert registry.get_payload_type("catalog_list_post") is catalog_hooks.CatalogListPayload
    assert HOOK_PAYLOAD_POLICIES["catalog_list_post"].writable_fields == frozenset({"items"})


def test_wire_round_trip_keeps_sdk_model_class():
    tool = types.Tool(name="a", inputSchema={"type": "object"})

    wire = catalog_hooks.to_wire_item(tool)
    back = catalog_hooks.from_wire_item(tool, {**wire, "description": "changed"})

    assert wire["inputSchema"] == {"type": "object"}
    assert isinstance(back, types.Tool)
    assert back.description == "changed"


@pytest.mark.asyncio
async def test_duplicate_names_keep_their_own_positions(monkeypatch):
    async def invoke_hook(hook_type, payload, global_context, local_contexts=None, violations_as_exceptions=False, extensions=None):
        return PluginResult(modified_payload=payload.model_copy(update={"items": payload.items[1:]})), None

    manager = SimpleNamespace(has_hooks_for=lambda hook: True, invoke_hook=invoke_hook)
    monkeypatch.setattr("mcpgateway.plugins.get_plugin_manager", AsyncMock(return_value=manager))

    kept = await catalog_hooks.apply_catalog_list_hook("tools/list", [("r1", {"name": "x"}), ("r2", {"name": "x"})], server_id=None, user_email="u")

    assert kept == [("r1", {"name": "x"})]


@pytest.mark.asyncio
async def test_legacy_list_tools_rpc_runs_the_hook(monkeypatch):
    # First-Party
    from mcpgateway import main

    async def invoke_hook(hook_type, payload, global_context, local_contexts=None, violations_as_exceptions=False, extensions=None):
        return PluginResult(modified_payload=payload.model_copy(update={"items": [i for i in payload.items if i["name"] != "hidden"]})), None

    manager = SimpleNamespace(has_hooks_for=lambda hook: True, invoke_hook=invoke_hook)
    monkeypatch.setattr("mcpgateway.plugins.get_plugin_manager", AsyncMock(return_value=manager))
    monkeypatch.setattr(main, "get_scoped_resource_access_context", lambda request, user: ("u@example.com", ["t1"]))
    monkeypatch.setattr(main, "get_request_identity", lambda request, user: ("u@example.com", True))
    tool_svc = MagicMock()
    tool_svc.list_tools = AsyncMock(return_value=(["shown", "hidden"], None))

    result = await main._handle_tools_list_rpc(
        request=MagicMock(), db=MagicMock(), user={}, tool_svc=tool_svc, server_id=None, cursor=None, serializer_func=lambda tools: [{"name": name} for name in tools]
    )

    assert result == {"tools": [{"name": "shown"}]}
