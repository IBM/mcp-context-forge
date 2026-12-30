# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_gateway_service_transfer.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for GatewayService.transfer_gateway_ownership.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from mcpgateway.services.gateway_service import GatewayNotFoundError, GatewayService
from mcpgateway.utils.error_formatter import PublicValidationError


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


def _transfer_results(gateway, tools=(), *following, user=None):
    """Provide the tool snapshot and the fresh locked rows."""
    snapshot = MagicMock()
    snapshot.all.return_value = [(tool.id, tool.owner_email, tool.integration_type) for tool in tools]
    return [_scalar_result(user or MagicMock()), snapshot, _scalar_result(gateway), _scalars_result(list(tools)), *following]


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

    mock_db.execute.side_effect = _transfer_results(gateway, (), _scalar_result(None), user=user)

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

    mock_db.execute.side_effect = _transfer_results(gateway, (), _scalar_result(None), user=user)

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

    mock_db.execute.side_effect = _transfer_results(gateway, (), _scalars_result([]), _scalars_result([]), user=user)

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
    mock_db.refresh.assert_called_once_with(gateway)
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
    mock_db.execute.side_effect = _transfer_results(gateway, (), _scalars_result([]), _scalars_result([]))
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
    tool.team_id = "old-team"
    tool.visibility = "private"
    mock_db.execute.side_effect = _transfer_results(gateway, [tool], _scalar_result(MagicMock()), _scalars_result([]), _scalars_result([]))
    lookup_cache = AsyncMock()
    owner_check = AsyncMock(return_value=owner_may_use_gateway)

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as mock_audit_fn,
        patch("mcpgateway.services.gateway_service._get_registry_cache", return_value=AsyncMock()),
        patch("mcpgateway.services.gateway_service._get_tool_lookup_cache", return_value=lookup_cache),
        patch.object(service.tool_service, "owner_may_use_gateway_credential", owner_check),
        patch.object(service, "convert_gateway_to_read"),
    ):
        await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com", target_team_id="new-team")

    lookup_cache.invalidate_gateway.assert_awaited_once_with("gw-1")
    snapshot = owner_check.await_args.args[2]
    assert (snapshot.owner_email, snapshot.team_id, snapshot.visibility) == ("old@example.com", "old-team", "team")
    details = mock_audit_fn.return_value.log_action.call_args.kwargs["details"]
    if owner_may_use_gateway:
        assert tool.owner_email == "target@example.com"
        assert (tool.team_id, tool.visibility) == ("new-team", "team")
        assert details["tools_kept_count"] == 0
        assert details["tools_kept"] == []
    else:
        assert tool.owner_email == "binder@example.com"
        assert (tool.team_id, tool.visibility) == ("old-team", "private")
        assert details["tools_kept_count"] == 1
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
    second_rest = MagicMock(id="rest-2", owner_email="old@example.com", integration_type="REST")
    orphan = MagicMock(id="orphan", owner_email=None, integration_type="REST")
    mock_db.execute.side_effect = _transfer_results(gateway, [mcp_tool, rest_tool, second_rest, orphan], _scalars_result([]), _scalars_result([]))
    owner_check = AsyncMock(side_effect=lambda _db, owner, _gw: owner == "old@example.com")

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service"),
        patch("mcpgateway.services.gateway_service._get_registry_cache", return_value=AsyncMock()),
        patch("mcpgateway.services.gateway_service._get_tool_lookup_cache", return_value=AsyncMock()),
        patch.object(service.tool_service, "owner_may_use_gateway_credential", owner_check),
        patch.object(service, "convert_gateway_to_read"),
    ):
        await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com")

    assert owner_check.await_count == 2
    assert {call.args[1] for call in owner_check.await_args_list} == {"old@example.com", None}
    assert mcp_tool.owner_email == "target@example.com"
    assert rest_tool.owner_email == "target@example.com"
    assert second_rest.owner_email == "target@example.com"
    assert orphan.owner_email is None


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [20, 21])
async def test_transfer_caps_kept_tool_audit_sample(service, mock_db, count):
    gateway = MagicMock(id="gw-1", visibility="public", owner_email="old@example.com", team_id=None)
    tools = [MagicMock(id=f"tool-{i:02}", owner_email="binder@example.com", integration_type="REST") for i in reversed(range(count))]
    mock_db.execute.side_effect = _transfer_results(gateway, tools, _scalars_result([]), _scalars_result([]))
    owner_check = AsyncMock(return_value=False)

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as audit,
        patch.object(service.tool_service, "owner_may_use_gateway_credential", owner_check),
        patch.object(service, "convert_gateway_to_read"),
    ):
        await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com")

    owner_check.assert_awaited_once()
    details = audit.return_value.log_action.call_args.kwargs["details"]
    assert details["tools_kept_count"] == count
    assert details["tools_kept"] == [f"tool-{i:02}" for i in range(20)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sqlstate", "pgcode"), [("55P03", None), (None, "55P03")])
async def test_transfer_rejects_locked_tool(service, mock_db, sqlstate, pgcode):
    """Release the gateway lock when a linked tool already has a writer."""
    gateway = MagicMock(id="gw-1", visibility="public", owner_email="old@example.com", team_id=None)
    conflict = OperationalError(None, None, MagicMock(sqlstate=sqlstate, pgcode=pgcode))
    mock_db.execute.side_effect = [*_transfer_results(gateway)[:3], conflict]

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as audit,
        pytest.raises(PublicValidationError, match=r"^A linked tool is locked\. Try again\.$"),
    ):
        await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com")

    mock_db.rollback.assert_called_once()
    mock_db.commit.assert_not_called()
    audit.assert_not_called()


@pytest.mark.asyncio
async def test_transfer_propagates_unrelated_tool_query_error(service, mock_db):
    gateway = MagicMock(id="gw-1", visibility="public", owner_email="old@example.com", team_id=None)
    failure = OperationalError(None, None, MagicMock(sqlstate="57014"))
    mock_db.execute.side_effect = [*_transfer_results(gateway)[:3], failure]

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as audit,
        pytest.raises(OperationalError) as error,
    ):
        await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com")

    assert error.value is failure
    mock_db.rollback.assert_not_called()
    mock_db.commit.assert_not_called()
    audit.assert_not_called()


@pytest.mark.asyncio
async def test_transfer_rejects_changed_tool_snapshot_before_writes(service, mock_db):
    gateway = MagicMock(id="gw-1", visibility="public", owner_email="old@example.com", team_id=None)
    original = MagicMock(id="tool-1", owner_email="old@example.com", integration_type="REST")
    locked = MagicMock(id=original.id, owner_email="different@example.com", integration_type="REST")
    mock_db.execute.side_effect = [*_transfer_results(gateway, [original])[:3], _scalars_result([locked])]

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as audit,
        patch.object(service.tool_service, "owner_may_use_gateway_credential", AsyncMock(return_value=True)),
        pytest.raises(PublicValidationError, match="The gateway changed during the transfer"),
    ):
        await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com")

    assert gateway.owner_email == original.owner_email == "old@example.com"
    assert locked.owner_email == "different@example.com"
    mock_db.rollback.assert_not_called()
    mock_db.commit.assert_not_called()
    audit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"owner_email": "other@example.com"}, {"team_id": "other-team"}, {"visibility": "public"}, None])
async def test_transfer_rejects_gateway_changed_while_unlocked(service, mock_db, change):
    """Abort if the locked gateway differs from the original gateway."""
    original = {"visibility": "team", "team_id": "old-team", "owner_email": "old@example.com", "id": "gw-1"}
    gateway = MagicMock(**original)
    relocked = MagicMock(**(original | change)) if change is not None else None
    tool = MagicMock(id="tool-1", owner_email="old@example.com", integration_type="REST")
    mock_db.execute.side_effect = _transfer_results(relocked, [tool])

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as audit,
        patch.object(service.tool_service, "owner_may_use_gateway_credential", AsyncMock(return_value=True)),
    ):
        with pytest.raises(ValueError, match="The gateway changed during the transfer. Try again."):
            await service.transfer_gateway_ownership(mock_db, "gw-1", "target@example.com", "actor@example.com")

    assert tool.owner_email == "old@example.com"
    mock_db.commit.assert_not_called()
    audit.assert_not_called()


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

    mock_db.execute.side_effect = _transfer_results(gateway, [tool], _scalar_result(member), _scalars_result([resource]), _scalars_result([prompt]), user=user)

    with (
        patch(
            "mcpgateway.services.gateway_service.get_for_update",
            return_value=gateway,
        ),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as mock_audit_fn,
        patch.object(service.tool_service, "owner_may_use_gateway_credential", AsyncMock(return_value=True)),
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

    mock_db.execute.side_effect = _transfer_results(gateway, (), _scalar_result(MagicMock()), _scalars_result([]), _scalars_result([]))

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
    assert mock_db.execute.call_count == 7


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

    mock_db.execute.side_effect = _transfer_results(gateway, [tool], _scalar_result(member), _scalars_result([resource]), _scalars_result([prompt]), user=user)

    with (
        patch("mcpgateway.services.gateway_service.get_for_update", return_value=gateway),
        patch("mcpgateway.services.gateway_service.get_audit_trail_service") as mock_audit_fn,
        patch.object(service.tool_service, "owner_may_use_gateway_credential", AsyncMock(return_value=True)),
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
