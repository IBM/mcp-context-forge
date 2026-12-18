# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/fixtures/extension_headers.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Test-only pre-fetch plugin for the resource and prompt extension header e2e.

The plugin acts only on resource URIs and prompt names that contain ``extheaders``.
It refuses an item whose URI or name also contains ``refuse``.
For every other matching item it sets ``X-Live-Caller`` in ``extensions.http.headers``.
"""

# Future
from __future__ import annotations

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

MARKER = "extheaders"
HEADER_NAME = "X-Live-Caller"
HEADER_VALUE = "live-caller"


def _decide(item: str, extensions: Extensions | None) -> tuple[bool, Extensions | None]:
    """Return whether the item may be read, and the extensions to return.

    Args:
        item: Resource URI or prompt name.
        extensions: Extensions given to the hook.

    Returns:
        ``(allowed, modified_extensions)``. ``modified_extensions`` is None when the plugin makes no change.
    """
    if MARKER not in item:
        return True, None
    if "refuse" in item:
        return False, None
    http = HttpExtension(headers={HEADER_NAME: HEADER_VALUE})
    return True, (extensions or Extensions()).model_copy(update={"http": http})


def _violation(item: str) -> PluginViolation:
    """Return the violation for a refused item.

    Args:
        item: Resource URI or prompt name.

    Returns:
        The violation.
    """
    return PluginViolation(reason="Read refused", description=f"The e2e plugin refuses {item}", code="EXTHEADERS_REFUSED", details={"item": item})


class ExtensionHeadersE2EPlugin(Plugin):
    """Sets an upstream header on matching reads and refuses matching ``refuse`` items."""

    async def resource_pre_fetch(self, payload: ResourcePreFetchPayload, context: PluginContext, extensions: Extensions) -> ResourcePreFetchResult:
        """Set the header or refuse the resource read.

        Args:
            payload: Resource pre-fetch payload.
            context: Plugin execution context.
            extensions: Request extensions.

        Returns:
            The plugin result.
        """
        allowed, modified = _decide(payload.uri, extensions)
        if not allowed:
            return ResourcePreFetchResult(continue_processing=False, violation=_violation(payload.uri))
        return ResourcePreFetchResult(modified_extensions=modified)

    async def prompt_pre_fetch(self, payload: PromptPrehookPayload, context: PluginContext, extensions: Extensions) -> PromptPrehookResult:
        """Set the header or refuse the prompt get.

        Args:
            payload: Prompt pre-fetch payload.
            context: Plugin execution context.
            extensions: Request extensions.

        Returns:
            The plugin result.
        """
        allowed, modified = _decide(payload.prompt_id, extensions)
        if not allowed:
            return PromptPrehookResult(continue_processing=False, violation=_violation(payload.prompt_id))
        return PromptPrehookResult(modified_extensions=modified)
