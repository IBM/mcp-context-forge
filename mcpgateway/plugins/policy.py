# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/plugins/policy.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Concrete hook payload policies for the gateway.

This module defines which payload fields plugins are allowed to modify
for each hook type.  The policies are injected into the PluginManager
at initialization time.

Examples:
    >>> from mcpgateway.plugins.policy import HOOK_PAYLOAD_POLICIES
    >>> "name" in HOOK_PAYLOAD_POLICIES["tool_pre_invoke"].writable_fields
    True
    >>> "result" in HOOK_PAYLOAD_POLICIES["tool_post_invoke"].writable_fields
    True
"""

# Third-Party
from cpex.framework.hooks.policies import HookPayloadPolicy

HOOK_PAYLOAD_POLICIES: dict[str, HookPayloadPolicy] = {
    # Tools
    "tool_pre_invoke": HookPayloadPolicy(writable_fields=frozenset({"name", "args", "headers"})),
    "tool_post_invoke": HookPayloadPolicy(writable_fields=frozenset({"result"})),
    # Prompts
    "prompt_pre_fetch": HookPayloadPolicy(writable_fields=frozenset({"args"})),
    "prompt_post_fetch": HookPayloadPolicy(writable_fields=frozenset({"result"})),
    # Resources
    "resource_pre_fetch": HookPayloadPolicy(writable_fields=frozenset({"uri", "metadata"})),
    "resource_post_fetch": HookPayloadPolicy(writable_fields=frozenset({"content"})),
    # Agents
    "agent_pre_invoke": HookPayloadPolicy(writable_fields=frozenset({"agent_id", "messages", "tools", "model", "system_prompt", "parameters", "headers"})),
    "agent_post_invoke": HookPayloadPolicy(writable_fields=frozenset({"messages", "tool_calls"})),
    # HTTP hooks (cross-type results — input and output payload types differ,
    # so field-level filtering is not applicable; policy presence authorises
    # the hook so it is never subject to default_hook_policy=deny).
    "http_pre_request": HookPayloadPolicy(writable_fields=frozenset({"headers"})),
    "http_post_request": HookPayloadPolicy(writable_fields=frozenset({"headers"})),
    "http_auth_resolve_user": HookPayloadPolicy(writable_fields=frozenset()),
    "http_auth_check_permission": HookPayloadPolicy(writable_fields=frozenset({"reason"})),
    # Catalog lists
    "catalog_list_post": HookPayloadPolicy(writable_fields=frozenset({"items"})),
}
