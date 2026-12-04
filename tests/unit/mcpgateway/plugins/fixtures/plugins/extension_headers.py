# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/plugins/fixtures/plugins/extension_headers.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Pre-fetch plugin and manager builder for extension header tests.

The plugin config selects the behavior:

- ``headers``: return these headers in ``extensions.http``.
- ``passthrough``: return the received extensions without ``http``.
- ``refuse``: refuse the read.
"""

# Standard
from typing import Any, Optional

# Third-Party
from cpex.framework import (
    Plugin,
    PluginContext,
    PluginViolation,
    PromptPrehookPayload,
    PromptPrehookResult,
    ResourcePreFetchPayload,
    ResourcePreFetchResult,
)
from cpex.framework.extensions import Extensions, HttpExtension
from cpex.framework.manager import TenantPluginManager
from cpex.framework.models import Config, PluginConfig, PluginResult

PRE_FETCH_HOOKS = ["resource_pre_fetch", "prompt_pre_fetch"]
CALLER_HEADERS = {"Authorization": "Bearer caller"}


class ExtensionHeaderPlugin(Plugin):
    """Pre-fetch plugin whose config selects headers, pass-through, or refusal."""

    def _decide(self, extensions: Optional[Extensions]) -> PluginResult:
        """Return the result that the plugin config selects.

        Args:
            extensions: Extensions given to the hook.

        Returns:
            The plugin result.
        """
        settings: dict[str, Any] = self.config.config or {}
        if settings.get("refuse"):
            return PluginResult(continue_processing=False, violation=PluginViolation(reason="denied", description="caller may not read", code="DENIED", details={}))
        base = extensions or Extensions()
        if settings.get("passthrough"):
            return PluginResult(modified_extensions=base.model_copy(update={"http": None}))
        return PluginResult(modified_extensions=base.model_copy(update={"http": HttpExtension(headers=settings.get("headers", CALLER_HEADERS))}))

    async def resource_pre_fetch(self, payload: ResourcePreFetchPayload, context: PluginContext, extensions: Extensions) -> ResourcePreFetchResult:
        """Apply the configured behavior to a resource read.

        Args:
            payload: Resource pre-fetch payload.
            context: Plugin execution context.
            extensions: Request extensions.

        Returns:
            The plugin result.
        """
        return self._decide(extensions)

    async def prompt_pre_fetch(self, payload: PromptPrehookPayload, context: PluginContext, extensions: Extensions) -> PromptPrehookResult:
        """Apply the configured behavior to a prompt get.

        Args:
            payload: Prompt pre-fetch payload.
            context: Plugin execution context.
            extensions: Request extensions.

        Returns:
            The plugin result.
        """
        return self._decide(extensions)


def pre_fetch_plugin(
    name: str = "pre-fetch",
    *,
    capabilities: tuple[str, ...] = (),
    mode: str = "sequential",
    priority: int = 100,
    hooks: Optional[list[str]] = None,
    **settings: Any,
) -> PluginConfig:
    """Return the config of one ``ExtensionHeaderPlugin``.

    Args:
        name: Plugin name.
        capabilities: Declared capabilities.
        mode: Plugin mode.
        priority: Plugin priority. A lower value runs first.
        hooks: Hooks to register. The default is both pre-fetch hooks.
        **settings: Plugin config: ``headers``, ``passthrough`` or ``refuse``.

    Returns:
        The plugin config.
    """
    return PluginConfig(
        name=name,
        kind=f"{__name__}.ExtensionHeaderPlugin",
        hooks=hooks or PRE_FETCH_HOOKS,
        mode=mode,
        priority=priority,
        capabilities=list(capabilities),
        config=settings,
    )


async def start_manager(*plugins: PluginConfig) -> TenantPluginManager:
    """Build and initialize a real cpex manager with the given plugins.

    Args:
        *plugins: Plugin configs.

    Returns:
        The initialized manager. The caller shuts it down.
    """
    manager = TenantPluginManager(config=Config(plugins=list(plugins)))
    await manager.initialize()
    return manager
