# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/plugins/catalog_hooks.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Catalog list hook: lets plugins remove or change items of an MCP list result.

The ``catalog_list_post`` hook runs after the gateway builds a ``tools/list``,
``prompts/list``, ``resources/list`` or ``resources/templates/list`` result and
before the result goes to the client. A plugin receives the items as MCP wire
dicts and returns the items to keep. A plugin can change a kept item (for
example narrow a tool ``inputSchema``). A plugin cannot add items: an item that
does not match an item of the input is dropped.
"""

# Standard
from enum import Enum
from typing import Any, Optional
import uuid

# Third-Party
from cpex.framework import GlobalContext, PluginError, PluginViolationError
from cpex.framework.models import PluginPayload, PluginResult
from pydantic import Field

# First-Party
from mcpgateway.utils.correlation_id import get_correlation_id
from mcpgateway.validation.jsonrpc import JSONRPCError


class CatalogHookType(str, Enum):
    """Catalog hook points.

    Examples:
        >>> CatalogHookType.CATALOG_LIST_POST.value
        'catalog_list_post'
    """

    CATALOG_LIST_POST = "catalog_list_post"


class CatalogListPayload(PluginPayload):
    """Payload of the ``catalog_list_post`` hook.

    Attributes:
        method: MCP list method, for example ``tools/list``.
        server_id: Virtual server of the request, or ``None`` for the unscoped endpoint.
        items: Items of the list result as MCP wire dicts.

    Examples:
        >>> payload = CatalogListPayload(method="tools/list", items=[{"name": "a"}])
        >>> payload.items[0]["name"]
        'a'
        >>> payload.server_id is None
        True
    """

    method: str
    server_id: Optional[str] = None
    items: list[dict[str, Any]] = Field(default_factory=list)


CatalogListResult = PluginResult[CatalogListPayload]

_ITEM_KEYS: dict[str, str] = {
    "tools/list": "name",
    "prompts/list": "name",
    "resources/list": "uri",
    "resources/templates/list": "uriTemplate",
}


def _register_catalog_hooks() -> None:
    """Register the catalog hook types in the cpex hook registry (idempotent)."""
    # First-Party
    from cpex.framework.hooks.registry import get_hook_registry  # pylint: disable=import-outside-toplevel

    registry = get_hook_registry()
    if not registry.is_registered(CatalogHookType.CATALOG_LIST_POST):
        registry.register_hook(CatalogHookType.CATALOG_LIST_POST, CatalogListPayload, CatalogListResult)


_register_catalog_hooks()


def to_wire_item(item: Any) -> dict[str, Any]:
    """Return one list item as an MCP wire dict.

    Args:
        item: A wire dict or an SDK model of a tool, prompt, resource or template.

    Returns:
        dict[str, Any]: The item in MCP wire form (camelCase keys).

    Examples:
        >>> to_wire_item({"name": "a"})
        {'name': 'a'}
    """
    if isinstance(item, dict):
        return item
    return item.model_dump(by_alias=True, exclude_none=True, mode="json")


def from_wire_item(original: Any, wire: dict[str, Any]) -> Any:
    """Return a kept item in the same form as its original.

    Args:
        original: The original item (wire dict or SDK model).
        wire: The item as the plugin returned it.

    Returns:
        Any: A wire dict, or an SDK model of the original class.

    Examples:
        >>> from_wire_item({"name": "a"}, {"name": "a", "description": "x"})
        {'name': 'a', 'description': 'x'}
    """
    if isinstance(original, dict):
        return wire
    return type(original).model_validate(wire)


async def apply_catalog_list_hook(
    method: str,
    items: list[tuple[Any, Any]],
    *,
    server_id: Optional[str],
    user_email: Optional[str],
) -> list[tuple[Any, Any]]:
    """Run ``catalog_list_post`` plugins on one batch of list items.

    Each item travels with an opaque position key (for example a database row id)
    so that callers can continue pagination after a filtered batch.

    Args:
        method: MCP list method.
        items: ``(position, item)`` pairs; an item is a wire dict or an SDK model.
        server_id: Virtual server of the request, or ``None``.
        user_email: Authenticated caller, passed to plugins as the global context user.

    Returns:
        list[tuple[Any, Any]]: The kept ``(position, item)`` pairs, in input order.

    Raises:
        JSONRPCError: When a plugin denies the list, raises, or returns items that do not convert.
            A plugin configured with ``on_error: ignore`` or ``disable`` does not raise; its failure leaves the list unchanged.

    Examples:
        >>> import asyncio
        >>> from unittest.mock import AsyncMock, patch
        >>> with patch("mcpgateway.plugins.get_plugin_manager", AsyncMock(return_value=None)):
        ...     asyncio.run(apply_catalog_list_hook("tools/list", [(1, {"name": "a"})], server_id=None, user_email="u"))
        [(1, {'name': 'a'})]
    """
    if not items:
        return items

    # First-Party
    from mcpgateway.plugins import get_plugin_manager  # pylint: disable=import-outside-toplevel

    manager = await (get_plugin_manager(server_id) if server_id else get_plugin_manager())
    if not manager or not manager.has_hooks_for(CatalogHookType.CATALOG_LIST_POST):
        return items

    wire_items = [to_wire_item(item) for _, item in items]
    global_context = GlobalContext(request_id=get_correlation_id() or uuid.uuid4().hex, server_id=server_id, user=user_email)
    try:
        result, _ = await manager.invoke_hook(
            CatalogHookType.CATALOG_LIST_POST,
            payload=CatalogListPayload(method=method, server_id=server_id, items=wire_items),
            global_context=global_context,
            violations_as_exceptions=True,
        )
    except PluginViolationError as exc:
        raise JSONRPCError(-32003, "Access denied", {"method": method}) from exc
    except PluginError as exc:
        raise JSONRPCError(-32603, "Catalog list plugin failed", {"method": method}) from exc

    if result is None or result.modified_payload is None:
        return items

    try:
        return _match_kept_items(method, items, wire_items, result.modified_payload.items)
    except (TypeError, ValueError, AttributeError) as exc:
        raise JSONRPCError(-32603, "Catalog list plugin returned invalid items", {"method": method}) from exc


def _match_kept_items(method: str, items: list[tuple[Any, Any]], wire_items: list[dict[str, Any]], returned: list[dict[str, Any]]) -> list[tuple[Any, Any]]:
    """Match plugin output to input items; keep input order so pagination cursors stay valid.

    Args:
        method: MCP list method.
        items: Input ``(position, item)`` pairs.
        wire_items: Input items as wire dicts, in the same order.
        returned: Items the plugin returned.

    Returns:
        list[tuple[Any, Any]]: Kept ``(position, item)`` pairs in input order. Items without an input match are dropped.

    Examples:
        >>> _match_kept_items("tools/list", [(1, {"name": "a"}), (2, {"name": "b"})], [{"name": "a"}, {"name": "b"}], [{"name": "b"}, {"name": "a"}, {"name": "x"}])
        [(1, {'name': 'a'}), (2, {'name': 'b'})]
    """
    key = _ITEM_KEYS.get(method, "name")
    unclaimed: dict[Any, list[int]] = {}
    for index, wire in enumerate(wire_items):
        unclaimed.setdefault(wire.get(key), []).append(index)

    kept: dict[int, tuple[Any, Any]] = {}
    for wire in returned:
        indexes = unclaimed.get(wire.get(key))
        if not indexes:
            continue
        index = indexes.pop(0)
        position, original = items[index]
        kept[index] = (position, from_wire_item(original, wire))
    return [kept[index] for index in sorted(kept)]
