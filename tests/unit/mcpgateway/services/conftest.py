# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/conftest.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Shared fixtures for the service unit tests.
"""

# Standard
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import pytest


@pytest.fixture
def stub_a2a_tool_sync():
    """Stub the A2A tool creation and update of the tool service.

    Use it in tests that exercise agent registration or update with a mocked session and ignore the tool.
    Tests that check tool behavior do not use it. They run the real tool service.
    """
    with (
        patch("mcpgateway.services.tool_service.tool_service.create_tool_from_a2a_agent", AsyncMock(return_value=MagicMock(id="tool-1"))),
        patch("mcpgateway.services.tool_service.tool_service.update_tool_from_a2a_agent", AsyncMock(return_value=None)),
    ):
        yield


@pytest.fixture
def stub_grpc_management_permission(monkeypatch):
    """Isolate a persistence test from authorization covered by real-database regressions.

    Returns:
        The mock management check for call assertions.
    """
    # First-Party
    from mcpgateway.services.grpc_service import GrpcService

    check = AsyncMock()
    monkeypatch.setattr(GrpcService, "_require_management_permission", check)
    return check
