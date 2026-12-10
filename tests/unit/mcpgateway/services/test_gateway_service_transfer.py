# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_gateway_service_transfer.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for GatewayService.transfer_gateway_ownership.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, call, MagicMock, patch

import pytest
from sqlalchemy.orm import Session

from mcpgateway.services.gateway_service import GatewayNotFoundError, GatewayService


@pytest.fixture
def mock_db():
    return MagicMock(spec=Session)


@pytest.fixture
def service():
    return GatewayService()


def _scalar_result(value):
    """Helper: mock db.execute() returning scalar_one_or_none()."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _scalars_result(items):
    """Helper: mock db.execute() returning scalars().all()."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = items
    return result


@pytest.mark.asyncio
async def test_transfer_target_user_not_found(service, mock_db):
    mock_db.execute.return_value = _scalar_result(None)

    with pytest.raises(ValueError, match="not found or inactive"):
        await service.transfer_gateway_ownership(
            mock_db, "gw-1", "nobody@example.com", "actor@example.com"
        )


@pytest.mark.asyncio
async def test_transfer_gateway_not_found(service, mock_db):
    mock_db.execute.return_value = _scalar_result(MagicMock())  # user found

    with patch(
        "mcpgateway.services.gateway_service.get_for_update", return_value=None
    ):
        with pytest.raises(GatewayNotFoundError, match="not found"):
            await service.transfer_gateway_ownership(
                mock_db, "gw-missing", "target@example.com", "actor@example.com"
            )


@pytest.mark.asyncio
async def test_transfer_team_gateway_target_not_member(service, mock_db):
    gateway = MagicMock()
    gateway.visibility = "team"
    gateway.team_id = "team-1"
    gateway.owner_email = "old@example.com"

    user = MagicMock()

    # user lookup, tools, team membership check (None)
    mock_db.execute.side_effect = [
        _scalar_result(user),
        _scalars_result([]),
        _scalar_result(None),
    ]

    with patch(
        "mcpgateway.services.gateway_service.get_for_update", return_value=gateway
    ):
        with pytest.raises(ValueError, match="not an active member"):
            await service.transfer_gateway_ownership(
                mock_db, "gw-1", "target@example.com", "actor@example.com"
            )


@pytest.mark.asyncio
async def test_transfer_with_explicit_target_team_not_member(service, mock_db):
    gateway = MagicMock()
    gateway.visibility = "public"
    gateway.team_id = None
    gateway.owner_email = "old@example.com"

    user = MagicMock()

    # user lookup, tools, target_team_id membership check (None)
    mock_db.execute.side_effect = [
        _scalar_result(user),
        _scalars_result([]),
        _scalar_result(None),
    ]

    with patch(
        "mcpgateway.services.gateway_service.get_for_update", return_value=gateway
    ):
        with pytest.raises(ValueError, match="not an active member of target team"):
            await service.transfer_gateway_ownership(
                mock_db,
                "gw-1",
                "target@example.com",
                "actor@example.com",
                target_team_id="new-team",
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("team_id", [None, "team-a"])
async def test_transfer_success_public_gateway(service, mock_db, team_id):
    """Ownership transfer audits the retained team through an independent session."""
    gateway = MagicMock()
    gateway.visibility = "public"
    gateway.team_id = team_id
    gateway.owner_email = "old@example.com"
    gateway.id = "gw-1"

    user = MagicMock()
    expected_read = MagicMock()

    # user lookup, then tools/resources/prompts queries (empty)
    mock_db.execute.side_effect = [
        _scalar_result(user),
        _scalars_result([]),
        _scalars_result([]),
        _scalars_result([]),
    ]

    with (
        patch(
            "mcpgateway.services.gateway_service.get_for_update",
            return_value=gateway,
        ),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as mock_audit_fn,
        patch.object(service, "convert_gateway_to_read", return_value=expected_read),
    ):
        mock_audit_fn.return_value = MagicMock()
        result = await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com")

    assert gateway.owner_email == "target@example.com"
    mock_db.commit.assert_called_once()
    assert mock_db.refresh.call_args_list == [call(gateway, with_for_update=True), call(gateway)]
    assert result is expected_read
    audit_kwargs = mock_audit_fn.return_value.log_action.call_args.kwargs
    assert audit_kwargs["team_id"] == team_id
    assert "db" not in audit_kwargs


@pytest.mark.asyncio
async def test_transfer_invalidates_gateways_tools_resources_prompts(service, mock_db):
    gateway = MagicMock()
    gateway.visibility = "public"
    gateway.team_id = None
    gateway.owner_email = "old@example.com"
    gateway.id = "gw-1"
    mock_db.execute.side_effect = [_scalar_result(MagicMock()), _scalars_result([]), _scalars_result([]), _scalars_result([])]
    cache = AsyncMock()

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service"),
        patch("mcpgateway.services.gateway_service._get_registry_cache", return_value=cache),
        patch.object(service, "convert_gateway_to_read"),
    ):
        await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com")

    cache.invalidate_gateways.assert_awaited_once()
    cache.invalidate_tools.assert_awaited_once()
    cache.invalidate_resources.assert_awaited_once()
    cache.invalidate_prompts.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_may_use_gateway", [True, False])
async def test_transfer_always_invalidates_tool_lookup_cache(service, mock_db, owner_may_use_gateway):
    """Cached gateway owner and team drive credential decisions, so every transfer drops them."""
    gateway = MagicMock()
    gateway.visibility = "team"
    gateway.team_id = "old-team"
    gateway.owner_email = "old@example.com"
    gateway.id = "gw-1"
    tool = MagicMock()
    tool.id = "tool-1"
    tool.owner_email = "binder@example.com"
    tool.integration_type = "REST"
    mock_db.execute.side_effect = [_scalar_result(MagicMock()), _scalars_result([tool]), _scalar_result(MagicMock()), _scalars_result([]), _scalars_result([])]
    lookup_cache = AsyncMock()
    owner_check = AsyncMock(return_value=owner_may_use_gateway)

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as mock_audit_fn,
        patch("mcpgateway.services.gateway_service._get_registry_cache", return_value=AsyncMock()),
        patch("mcpgateway.services.gateway_service._get_tool_lookup_cache", return_value=lookup_cache),
        patch.object(service.tool_service, "_owner_may_use_gateway_credential", owner_check),
        patch.object(service, "convert_gateway_to_read"),
    ):
        await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com", target_team_id="new-team")

    lookup_cache.invalidate_gateway.assert_awaited_once_with("gw-1")
    snapshot = owner_check.await_args.args[2]
    assert (snapshot.owner_email, snapshot.team_id, snapshot.visibility) == ("old@example.com", "old-team", "team")
    details = mock_audit_fn.return_value.log_action.call_args.kwargs["details"]
    if owner_may_use_gateway:
        assert tool.owner_email == "target@example.com"
        assert details["tools_kept"] == []
    else:
        assert tool.owner_email == "binder@example.com"
        assert details["tools_kept"] == ["tool-1"]


@pytest.mark.asyncio
async def test_transfer_decides_once_per_tool_owner(service, mock_db):
    """REST tools of the same owner share one decision; a REST tool without owner stays; MCP tools always move."""
    gateway = MagicMock()
    gateway.visibility = "public"
    gateway.team_id = None
    gateway.owner_email = "old@example.com"
    gateway.id = "gw-1"
    mcp_tool = MagicMock(id="mcp", owner_email=None, integration_type="MCP")
    rest_tool = MagicMock(id="rest", owner_email="old@example.com", integration_type="REST")
    orphan = MagicMock(id="orphan", owner_email=None, integration_type="REST")
    mock_db.execute.side_effect = [_scalar_result(MagicMock()), _scalars_result([mcp_tool, rest_tool, orphan]), _scalars_result([]), _scalars_result([])]
    owner_check = AsyncMock(side_effect=lambda _db, owner, _gw: owner == "old@example.com")

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service"),
        patch("mcpgateway.services.gateway_service._get_registry_cache", return_value=AsyncMock()),
        patch("mcpgateway.services.gateway_service._get_tool_lookup_cache", return_value=AsyncMock()),
        patch.object(service.tool_service, "_owner_may_use_gateway_credential", owner_check),
        patch.object(service, "convert_gateway_to_read"),
    ):
        await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com")

    assert {call.args[1] for call in owner_check.await_args_list} == {"old@example.com", None}
    assert mcp_tool.owner_email == "target@example.com"
    assert rest_tool.owner_email == "target@example.com"
    assert orphan.owner_email is None


@pytest.mark.asyncio
async def test_transfer_rejects_gateway_changed_while_unlocked(service, mock_db):
    """The ownership lookups release the row lock, so a concurrent change aborts the transfer."""
    gateway = MagicMock(visibility="team", team_id="old-team", owner_email="old@example.com", id="gw-1")
    tool = MagicMock(id="tool-1", owner_email="old@example.com", integration_type="REST")
    mock_db.execute.side_effect = [_scalar_result(MagicMock()), _scalars_result([tool])]
    mock_db.refresh.side_effect = lambda gw, **_kw: setattr(gw, "owner_email", "other@example.com")

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch.object(service.tool_service, "_owner_may_use_gateway_credential", AsyncMock(return_value=True)),
    ):
        with pytest.raises(ValueError, match="changed during the transfer"):
            await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com")

    mock_db.refresh.assert_called_once_with(gateway, with_for_update=True)
    assert tool.owner_email == "old@example.com"
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_transfer_updates_linked_entities_and_team(service, mock_db):
    gateway = MagicMock()
    gateway.visibility = "public"
    gateway.team_id = None
    gateway.owner_email = "old@example.com"
    gateway.id = "gw-1"

    user = MagicMock()
    tool = MagicMock()
    resource = MagicMock()
    prompt = MagicMock()
    member = MagicMock()  # membership check passes

    # user lookup, tools, target_team_id membership, resources, prompts
    mock_db.execute.side_effect = [
        _scalar_result(user),
        _scalars_result([tool]),
        _scalar_result(member),
        _scalars_result([resource]),
        _scalars_result([prompt]),
    ]

    with (
        patch(
            "mcpgateway.services.gateway_service.get_for_update",
            return_value=gateway,
        ),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as mock_audit_fn,
        patch.object(service.tool_service, "_owner_may_use_gateway_credential", AsyncMock(return_value=True)),
        patch.object(service, "convert_gateway_to_read", return_value=MagicMock()),
    ):
        mock_audit_fn.return_value = MagicMock()
        await service.transfer_gateway_ownership(
            mock_db,
            "gw-1",
            "target@example.com",
            "actor@example.com",
            target_team_id="new-team",
        )

    assert gateway.owner_email == "target@example.com"
    assert gateway.team_id == "new-team"
    assert tool.owner_email == "target@example.com"
    assert tool.team_id == "new-team"
    assert resource.owner_email == "target@example.com"
    assert resource.team_id == "new-team"
    assert prompt.owner_email == "target@example.com"
    assert prompt.team_id == "new-team"
    audit_kwargs = mock_audit_fn.return_value.log_action.call_args.kwargs
    assert audit_kwargs["team_id"] == "new-team"
    assert "db" not in audit_kwargs


@pytest.mark.asyncio
async def test_transfer_team_gateway_with_explicit_target_team_checks_membership_once(service, mock_db):
    """A team gateway with an explicit target team performs one membership lookup."""
    gateway = MagicMock()
    gateway.visibility = "team"
    gateway.team_id = "old-team"
    gateway.owner_email = "old@example.com"
    gateway.id = "gw-team"

    mock_db.execute.side_effect = [
        _scalar_result(MagicMock()),  # target user
        _scalars_result([]),  # tools
        _scalar_result(MagicMock()),  # target team membership
        _scalars_result([]),  # resources
        _scalars_result([]),  # prompts
    ]

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as mock_audit_fn,
        patch.object(service, "convert_gateway_to_read", return_value=MagicMock()),
    ):
        mock_audit_fn.return_value = MagicMock()
        await service.transfer_gateway_ownership(
            mock_db,
            "gw-team",
            "target@example.com",
            "actor@example.com",
            target_team_id="new-team",
        )

    assert gateway.team_id == "new-team"
    assert mock_db.execute.call_count == 5


@pytest.mark.asyncio
async def test_transfer_private_gateway_to_team_coerces_visibility(service, mock_db):
    """Private gateway+linked entities become team-visible when transferred to a team."""
    gateway = MagicMock()
    gateway.visibility = "private"
    gateway.team_id = None
    gateway.owner_email = "old@example.com"
    gateway.id = "gw-priv"

    tool = MagicMock()
    tool.visibility = "private"
    resource = MagicMock()
    resource.visibility = "private"
    prompt = MagicMock()
    prompt.visibility = "private"
    user = MagicMock()
    member = MagicMock()

    mock_db.execute.side_effect = [
        _scalar_result(user),
        _scalars_result([tool]),
        _scalar_result(member),
        _scalars_result([resource]),
        _scalars_result([prompt]),
    ]

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as mock_audit_fn,
        patch.object(service.tool_service, "_owner_may_use_gateway_credential", AsyncMock(return_value=True)),
        patch.object(service, "convert_gateway_to_read", return_value=MagicMock()),
    ):
        mock_audit_fn.return_value = MagicMock()
        await service.transfer_gateway_ownership(
            mock_db, "gw-priv", "target@example.com", "actor@example.com", target_team_id="new-team"
        )

    assert gateway.visibility == "team"
    assert tool.visibility == "team"
    assert resource.visibility == "team"
    assert prompt.visibility == "team"


@pytest.mark.asyncio
async def test_transfer_scoped_token_cannot_mutate_gateway_outside_scope(service, mock_db):
    """Scoped administrators cannot transfer gateways outside their token teams."""
    gateway = MagicMock()
    gateway.visibility = "public"
    gateway.team_id = "foreign-team"
    gateway.owner_email = "old@example.com"

    mock_db.execute.return_value = _scalar_result(MagicMock())  # target user found

    with patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway):
        with pytest.raises(ValueError, match="outside.*scope"):
            await service.transfer_gateway_ownership(
                mock_db,
                "gw-1",
                "target@example.com",
                "actor@example.com",
                token_teams=["allowed-team"],
            )

    mock_db.commit.assert_not_called()
