# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_server_association_visibility.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Deny-path tests for tool, resource and prompt attachments on virtual servers (#7684).
"""

# Standard
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# Third-Party
import pytest

# First-Party
from mcpgateway.services.server_service import (
    ServerError,
    _require_visible_server_entities,
)

T1 = "item-1"
T2 = "item-2"


def _check_type(kind):
    """Drive each type through the same dispatcher as register and update."""
    field = f"associated_{kind}s"

    async def check(db, ids, caller, teams, attached=()):
        request = SimpleNamespace(**{field: ids})
        current = SimpleNamespace(tools=[], resources=[], prompts=[])
        setattr(current, f"{kind}s", attached)
        await _require_visible_server_entities(db, request, caller, teams, current=current)

    return check


_CASES = tuple((kind, _check_type(kind)) for kind in ("tool", "resource", "prompt"))


def _scoped_item(item_id, visibility, team_id=None, owner_email=None):
    """Build a stand-in with the visibility fields the access helpers read."""
    return SimpleNamespace(id=item_id, visibility=visibility, team_id=team_id, owner_email=owner_email)


def _db_returning(*rows):
    """Return a session whose execute().scalars().all() yields the given rows."""
    db = MagicMock()
    db.execute.return_value.scalars.return_value.all.return_value = list(rows)
    return db


@pytest.fixture(autouse=True)
def _caller_is_not_admin():
    """Treat every caller as a non-admin in the type-specific access helpers."""
    with (
        patch("mcpgateway.services.tool_service.is_user_admin", return_value=False),
        patch("mcpgateway.services.resource_service.is_user_admin", return_value=False),
        patch("mcpgateway.services.prompt_service.is_user_admin", return_value=False),
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_public_item_is_allowed_for_a_public_only_token(_kind, require_visible):
    """A public item is visible to a public-only token."""
    await require_visible(_db_returning(_scoped_item(T1, "public")), [T1], "user@example.com", [])


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_item_from_another_team_is_denied(_kind, require_visible):
    """A team item from another team cannot be attached."""
    item = _scoped_item(T1, "team", team_id="team-b")

    with pytest.raises(ServerError) as exc:
        await require_visible(_db_returning(item), [T1], "user@example.com", ["team-a"])

    assert str(exc.value) == f"{_kind.capitalize()}s with ids {[T1]} do not exist."


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_item_of_the_caller_team_is_allowed(_kind, require_visible):
    """A team item from the caller's team can be attached."""
    item = _scoped_item(T1, "team", team_id="team-a")

    await require_visible(_db_returning(item), [T1], "user@example.com", ["team-a"])


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_team_item_is_denied_for_a_public_only_token(_kind, require_visible):
    """A public-only token cannot attach a team item."""
    item = _scoped_item(T1, "team", team_id="team-a")

    with pytest.raises(ServerError):
        await require_visible(_db_returning(item), [T1], "user@example.com", [])


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_private_item_of_another_user_is_denied(_kind, require_visible):
    """A private item owned by someone else cannot be attached."""
    item = _scoped_item(T1, "private", owner_email="owner@example.com")

    with pytest.raises(ServerError):
        await require_visible(_db_returning(item), [T1], "user@example.com", ["team-a"])


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_private_item_of_the_caller_is_allowed(_kind, require_visible):
    """The owner can attach their own private item."""
    item = _scoped_item(T1, "private", owner_email="user@example.com")

    await require_visible(_db_returning(item), [T1], "user@example.com", ["team-a"])


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_unknown_id_is_denied(_kind, require_visible):
    """An unknown ID is rejected."""
    with pytest.raises(ServerError) as exc:
        await require_visible(_db_returning(), [T1], "user@example.com", ["team-a"])

    assert str(exc.value) == f"{_kind.capitalize()}s with ids {[T1]} do not exist."


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_missing_and_invisible_items_return_the_same_error(_kind, require_visible):
    """A missing ID and an invisible ID produce the same error."""
    hidden = _scoped_item(T1, "private", owner_email="owner@example.com")

    with pytest.raises(ServerError) as missing:
        await require_visible(_db_returning(), [T1], "user@example.com", ["team-a"])
    with pytest.raises(ServerError) as invisible:
        await require_visible(_db_returning(hidden), [T1], "user@example.com", ["team-a"])

    assert str(missing.value) == str(invisible.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_one_invisible_item_denies_the_whole_request(_kind, require_visible):
    """One hidden ID rejects the request even when another ID is visible."""
    visible, hidden = _scoped_item(T1, "public"), _scoped_item(T2, "team", team_id="team-b")

    with pytest.raises(ServerError):
        await require_visible(_db_returning(visible, hidden), [T1, T2], "user@example.com", ["team-a"])


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_item_already_on_the_server_needs_no_new_check(_kind, require_visible):
    """An item already attached stays allowed, even if it would now be invisible."""
    attached = _scoped_item(T1, "team", team_id="team-b")

    await require_visible(_db_returning(), [T1], "user@example.com", ["team-a"], attached=[attached])


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_no_ids_runs_no_query(_kind, require_visible):
    """Omitting IDs, or sending an empty list, does not query the catalog."""
    db = _db_returning()

    await require_visible(db, None, "user@example.com", [])
    await require_visible(db, [], "user@example.com", [])

    db.execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("_kind,require_visible", _CASES)
async def test_missing_caller_context_fails_closed(_kind, require_visible):
    """Attaching a new ID requires a caller or explicit token scope."""
    db = _db_returning()
    with pytest.raises(ServerError) as exc:
        await require_visible(db, [T1], None, None)
    assert str(exc.value) == f"{_kind.capitalize()}s with ids {[T1]} do not exist."
    db.execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,require_visible", _CASES)
async def test_authenticated_admin_can_attach_team_item(kind, require_visible):
    """An authenticated admin with unrestricted token scope can attach a team item."""
    with patch(f"mcpgateway.services.{kind}_service.is_user_admin", return_value=True):
        await require_visible(_db_returning(_scoped_item(T1, "team", "team-a")), [T1], "admin@example.com", None)


@pytest.mark.asyncio
async def test_non_admin_unscoped_token_uses_db_team_membership():
    """With token_teams=None and a non-admin caller, membership comes from the database."""
    item = _scoped_item(T1, "team", team_id="team-a")
    db = _db_returning(item)
    db.scalars.return_value.all.return_value = ["team-a"]
    await _require_visible_server_entities(db, SimpleNamespace(associated_tools=[T1], associated_resources=None, associated_prompts=None), "user@example.com", None)
    assert db.scalars.call_count == 1

    other = _scoped_item(T2, "team", team_id="team-b")
    denied_db = _db_returning(other)
    denied_db.scalars.return_value.all.return_value = ["team-a"]
    with pytest.raises(ServerError) as exc:
        await _require_visible_server_entities(
            denied_db,
            SimpleNamespace(associated_tools=[T2], associated_resources=None, associated_prompts=None),
            "user@example.com",
            None,
        )
    assert str(exc.value) == f"Tools with ids {[T2]} do not exist."


@pytest.mark.parametrize("schema_name", ["ServerCreate", "ServerUpdate"])
def test_schema_normalizes_association_once(schema_name):
    """The validator and persistence receive the same normalized field."""
    from mcpgateway import schemas

    schema = getattr(schemas, schema_name)(name="Test server", associated_tools=[" 550e8400-e29b-41d4-a716-446655440001 "])  # pragma: allowlist secret
    assert schema.associated_tools == ["550e8400e29b41d4a716446655440001"]  # pragma: allowlist secret


@pytest.mark.asyncio
@pytest.mark.parametrize("updating", [False, True])
async def test_server_write_rolls_back_when_association_is_unavailable(updating):
    """Register and update keep a denial before association persistence."""
    from mcpgateway.schemas import ServerCreate, ServerUpdate
    from mcpgateway.services.server_service import ServerAssociationVisibilityError, ServerService

    db = _db_returning()
    item_id = "550e8400e29b41d4a716446655440001"  # pragma: allowlist secret
    actor = "user@example.com"
    service = ServerService()
    existing = SimpleNamespace(id="server-id", tools=[], resources=[], prompts=[], a2a_agents=[])
    try:
        with (
            patch("mcpgateway.services.server_service.get_for_update", return_value=existing if updating else None),
            patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", return_value=True),
            patch("mcpgateway.services.server_service._associate_server_entities") as attach,
            patch("mcpgateway.services.server_service._update_server_associations") as replace,
            pytest.raises(ServerAssociationVisibilityError) as exc,
        ):
            if updating:
                await service.update_server(db, existing.id, ServerUpdate(associated_tools=[item_id]), actor, token_teams=[])
            else:
                await service.register_server(db, ServerCreate(name="Test server", associated_tools=[item_id]), owner_email=actor, token_teams=[])
        method = "update" if updating else "register"
        assert str(exc.value) == f"Failed to {method} server: Tools with ids {[item_id]} do not exist."
        db.rollback.assert_called_once()
        db.commit.assert_not_called()
        attach.assert_not_called()
        replace.assert_not_called()
    finally:
        await service._http_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope,lookup_count", [(None, 1), (["team-a"], 0)])
async def test_bulk_associations_reuse_membership_without_committing(scope, lookup_count):
    """Resolve teams at most once across attachment kinds, without committing."""
    rows = [_scoped_item(f"item-{i}", "team", team_id="team-a") for i in range(100)]
    ids = [row.id for row in rows]
    db = _db_returning(*rows)
    db.scalars.return_value.all.return_value = ["team-a"]
    request = SimpleNamespace(associated_tools=ids, associated_resources=ids, associated_prompts=ids)
    await _require_visible_server_entities(db, request, "user@example.com", scope)
    assert db.execute.call_count == 3
    assert db.scalars.call_count == lookup_count
    db.commit.assert_not_called()
