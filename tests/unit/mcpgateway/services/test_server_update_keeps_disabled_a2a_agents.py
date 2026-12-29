"""An update that echoes back the read's agent list must not detach disabled agents.

A client reads a virtual server, then sends the same ``associated_a2a_agents``
list back in an update. The read only lists agents that are both enabled and
visible, so the update detached every attached agent that was disabled. Agents
hidden from the caller are already preserved; disabled ones are preserved the
same way now.
"""

from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from mcpgateway.db import A2AAgent as DbA2AAgent
from mcpgateway.db import Server as DbServer
from mcpgateway.schemas import ServerUpdate

# Fixtures shared with the server service tests.
from tests.unit.mcpgateway.services.test_server_service import (  # noqa: F401
    mock_prompt,
    mock_resource,
    mock_server,
    mock_tool,
    server_service,
)


@pytest.mark.asyncio
async def test_update_keeps_an_attached_disabled_agent(server_service, mock_server, test_db=None):
    disabled = MagicMock(spec=DbA2AAgent)
    disabled.id = "550e8400e29b41d4a716446655440a01"  # pragma: allowlist secret
    disabled.enabled = False
    mock_server.a2a_agents = [disabled]

    db = MagicMock()
    db.get = Mock(side_effect=lambda cls, _id, options=None: mock_server if (cls, _id) == (DbServer, 1) else None)
    db.execute = Mock(side_effect=lambda stmt: Mock(scalar_one_or_none=Mock(return_value=mock_server if stmt.column_descriptions[0]["type"] is DbServer else None)))
    db.commit = Mock()
    db.refresh = Mock()

    captured = {}

    def _capture(_db, _server, update):
        captured["update"] = update

    server_service._notify_server_updated = AsyncMock()
    server_service.convert_server_to_read = Mock(return_value=MagicMock())

    server_update = ServerUpdate(name="test_server", associated_a2a_agents=["550e8400e29b41d4a716446655440a02"])  # pragma: allowlist secret

    with (
        patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", new=AsyncMock(return_value=True)),
        patch("mcpgateway.services.server_service.get_for_update", side_effect=lambda *args, **kwargs: None if kwargs.get("where") is not None else mock_server),
        patch("mcpgateway.services.server_service.agent_visible_to", return_value=True),
        patch("mcpgateway.services.server_service._require_visible_a2a_agents"),
        patch("mcpgateway.services.server_service._update_server_associations", side_effect=_capture),
        patch("mcpgateway.services.server_service._get_tool_lookup_cache", return_value=MagicMock(invalidate_server=AsyncMock())),
    ):
        await server_service.update_server(db, 1, server_update, "user@example.com")

    assert captured["update"].associated_a2a_agents == ["550e8400e29b41d4a716446655440a02", "550e8400e29b41d4a716446655440a01"]  # pragma: allowlist secret
