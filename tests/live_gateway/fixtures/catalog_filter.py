# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/fixtures/catalog_filter.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Test-only ``catalog_list_post`` plugin for the catalog list hook e2e.

Removes list items whose name starts with ``hidden``. Raises when an item name
starts with ``boom``, so the test can check the error path.
"""

# Future
from __future__ import annotations

# Third-Party
from cpex.framework import Plugin, PluginContext, PluginResult

# First-Party
from mcpgateway.plugins.catalog_hooks import CatalogListPayload


class CatalogFilterE2EPlugin(Plugin):
    """Hide ``hidden`` items and fail on ``boom`` items."""

    async def catalog_list_post(self, payload: CatalogListPayload, context: PluginContext) -> PluginResult[CatalogListPayload]:
        """Filter the list items.

        Args:
            payload: The catalog list payload.
            context: Plugin execution context.

        Returns:
            The payload without ``hidden`` items.

        Raises:
            RuntimeError: When an item name starts with ``boom``.
        """
        names = [str(item.get("name", "")) for item in payload.items]
        if any(name.startswith("boom") for name in names):
            raise RuntimeError("catalog filter e2e failure")
        kept = [item for item in payload.items if not str(item.get("name", "")).startswith("hidden")]
        return PluginResult(modified_payload=payload.model_copy(update={"items": kept}))
