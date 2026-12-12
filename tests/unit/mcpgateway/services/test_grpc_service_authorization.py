# -*- coding: utf-8 -*-
# Copyright contributors to the MCP-CONTEXT-FORGE project
# SPDX-License-Identifier: Apache-2.0
"""Location: ./tests/unit/mcpgateway/services/test_grpc_service_authorization.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Regression tests for gRPC service isolation and metadata disclosure.
"""

# Standard
from unittest.mock import AsyncMock, patch

# Third-Party
import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.db import Base, EmailTeam, EmailTeamMember, EmailUser
from mcpgateway.db import GrpcService as DbGrpcService
from mcpgateway.db import Role, Server, Tool, UserRole
from mcpgateway.schemas import GrpcServiceCreate, GrpcServiceUpdate
from mcpgateway.services.grpc_service import GrpcService, GrpcServiceNotFoundError
from mcpgateway.services.permission_service import PermissionService
from mcpgateway.utils.grpc_validation import GrpcServiceError

_SERVICE_A = "a" * 32
_SERVICE_B = "b" * 32


@pytest.fixture
def grpc_world(monkeypatch, mock_permission_service):
    """Create independent teams and a delegated gRPC administrator in an isolated database."""
    monkeypatch.setattr("mcpgateway.middleware.rbac.PermissionService", PermissionService)
    monkeypatch.setattr("mcpgateway.config.settings.permission_audit_enabled", False)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([EmailUser(email="a@example.com", is_admin=False), EmailUser(email="b@example.com", is_admin=False)])
        db.flush()
        for suffix in ("a", "b"):
            db.add(EmailTeam(id=f"team-{suffix}", name=f"Team {suffix}", slug=f"team-{suffix}", created_by=f"{suffix}@example.com"))
        db.flush()
        for suffix in ("a", "b"):
            db.add(EmailTeamMember(team_id=f"team-{suffix}", user_email=f"{suffix}@example.com"))
        role = Role(name="grpc-manager", scope="team", permissions=["admin.grpc"], created_by="a@example.com")
        db.add(role)
        db.flush()
        db.add(UserRole(user_email="a@example.com", role_id=role.id, scope="team", scope_id="team-a", granted_by="a@example.com"))
        for suffix in ("a", "b"):
            db.add(
                DbGrpcService(
                    id=suffix * 32,
                    name=f"service-{suffix}",
                    slug=f"service-{suffix}",
                    target="93.184.215.14:443",
                    team_id=f"team-{suffix}",
                    owner_email=f"{suffix}@example.com",
                    visibility="team",
                    reflection_enabled=False,
                    grpc_metadata={"authorization": "lab-value"},
                )
            )
        db.commit()
        user = {"email": "a@example.com", "token_use": "session", "token_teams": ["team-a"], "is_admin": False, "db": db}
        yield db, GrpcService(), user
    engine.dispose()


@pytest.mark.parametrize("operation", ["get", "update", "state", "toggle", "delete", "reflect", "methods"])
async def test_other_team_service_is_hidden(grpc_world, operation):
    """Reject every operation on a hidden service before mutation or reflection."""
    db, service, user = grpc_world
    kwargs = {"user_email": user["email"], "token_teams": ["team-a"]}
    with patch.object(service, "_perform_reflection", new_callable=AsyncMock) as reflect:
        with pytest.raises(GrpcServiceNotFoundError):
            if operation == "get":
                await service.get_service(db, _SERVICE_B, **kwargs)
            elif operation == "update":
                await service.update_service(db, _SERVICE_B, GrpcServiceUpdate(target="93.184.215.15:443"), user_context=user, **kwargs)
            elif operation in ("state", "toggle"):
                await service.set_service_state(db, _SERVICE_B, False if operation == "state" else None, user_context=user, **kwargs)
            elif operation == "delete":
                await service.delete_service(db, _SERVICE_B, user_context=user, **kwargs)
            elif operation == "reflect":
                await service.reflect_service(db, _SERVICE_B, user_context=user, **kwargs)
            else:
                await service.get_service_methods(db, _SERVICE_B, **kwargs)
        reflect.assert_not_awaited()
    victim = db.get(DbGrpcService, _SERVICE_B)
    assert victim.target == "93.184.215.14:443"
    assert victim.enabled is True
    assert victim.version == 1


@pytest.mark.parametrize("team_id,expected", [(None, [_SERVICE_A]), ("team-a", [_SERVICE_A]), ("team-b", [])])
async def test_list_filters_without_optional_team_parameter(grpc_world, team_id, expected):
    """Apply token scope before an optional team filter."""
    db, service, user = grpc_world
    rows, _ = await service.list_services(db, user_email=user["email"], token_teams=["team-a"], team_id=team_id)
    assert sorted(row.id for row in rows) == expected


async def test_empty_update_masks_metadata_and_preserves_storage(grpc_world):
    """Return masked metadata without changing the stored value."""
    db, service, user = grpc_world
    result = await service.update_service(db, _SERVICE_A, GrpcServiceUpdate(), user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert "lab-value" not in result.model_dump_json()
    assert result.grpc_metadata == {"authorization": "*****"}
    assert db.get(DbGrpcService, _SERVICE_A).grpc_metadata == {"authorization": "lab-value"}
    await service.update_service(db, _SERVICE_A, GrpcServiceUpdate(grpc_metadata=result.grpc_metadata), user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert db.get(DbGrpcService, _SERVICE_A).grpc_metadata == {"authorization": "lab-value"}


async def test_public_visibility_does_not_grant_mutation_permission(grpc_world):
    """Reject mutations of another team's public service."""
    db, service, user = grpc_world
    db.get(DbGrpcService, _SERVICE_B).visibility = "public"
    db.commit()
    with pytest.raises(PermissionError):
        await service.update_service(db, _SERVICE_B, GrpcServiceUpdate(), user_email=user["email"], token_teams=["team-a"], user_context=user)


async def test_same_team_without_capability_cannot_mutate(grpc_world):
    """Require the management capability independently of visibility."""
    db, service, user = grpc_world
    db.execute(select(UserRole)).scalar_one().is_active = False
    db.commit()
    with pytest.raises(PermissionError):
        await service.set_service_state(db, _SERVICE_A, False, user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert db.get(DbGrpcService, _SERVICE_A).enabled is True


async def test_identityless_lookup_hides_team_service(grpc_world):
    """Deny a direct service mutation without an authenticated principal."""
    db, service, _user = grpc_world
    with pytest.raises(GrpcServiceNotFoundError):
        await service.update_service(db, _SERVICE_A, GrpcServiceUpdate())


async def test_authorized_state_and_reflection_keep_metadata_masked(grpc_world):
    """Allow same-team management without disclosing metadata."""
    db, service, user = grpc_world
    kwargs = {"user_email": user["email"], "token_teams": ["team-a"], "user_context": user}
    result = await service.set_service_state(db, _SERVICE_A, None, **kwargs)
    assert result.enabled is False
    assert "lab-value" not in result.model_dump_json()
    with patch.object(service, "_perform_reflection", new_callable=AsyncMock) as reflect:
        result = await service.reflect_service(db, _SERVICE_A, **kwargs)
        reflect.assert_awaited_once()
    assert "lab-value" not in result.model_dump_json()


@pytest.mark.parametrize("visibility", ["team", "private", "public"])
async def test_public_only_scope_has_no_private_or_team_access(grpc_world, visibility):
    """Suppress owner access for public-only scope."""
    db, service, user = grpc_world
    db.get(DbGrpcService, _SERVICE_A).visibility = visibility
    db.commit()
    rows, _ = await service.list_services(db, user_email=user["email"], token_teams=[])
    assert [row.id for row in rows] == ([_SERVICE_A] if visibility == "public" else [])


async def test_create_rejects_another_team_and_client_owner(grpc_world):
    """Reject a team outside token scope and derive ownership from the caller."""
    db, service, user = grpc_world
    body = GrpcServiceCreate(name="new-service", target="93.184.215.14:443", team_id="team-b", reflection_enabled=False)
    with pytest.raises(PermissionError):
        await service.register_service(db, body, user_email=user["email"], token_teams=["team-a"], user_context=user)
    body.team_id = "team-a"
    body.owner_email = "b@example.com"
    result = await service.register_service(db, body, user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert result.owner_email == user["email"]


@pytest.mark.parametrize("suffix,method", [("", "PUT"), ("/state", "POST"), ("/delete", "POST"), ("/reflect", "POST"), ("/methods", "GET")])
def test_middleware_recognizes_grpc_service_targets(grpc_world, suffix, method):
    """Apply ownership checks to each gRPC route shape."""
    # First-Party
    from mcpgateway.middleware.token_scoping import ResourceOwnershipResult, TokenScopingMiddleware

    db, _service, user = grpc_world
    victim = db.get(DbGrpcService, _SERVICE_B)
    middleware = TokenScopingMiddleware()  # type: ignore[no-untyped-call]
    result = middleware._check_resource_team_ownership(f"/admin/grpc/{victim.id}{suffix}", ["team-a"], db=db, _user_email=user["email"], method=method)
    assert result is ResourceOwnershipResult.DENIED


async def test_narrowed_session_cannot_manage_another_membership(grpc_world):
    """Keep another DB membership outside a narrowed session's visibility scope."""
    db, service, user = grpc_world
    db.add(EmailTeamMember(team_id="team-b", user_email=user["email"]))
    db.commit()
    with pytest.raises(GrpcServiceNotFoundError):
        await service.update_service(db, _SERVICE_B, GrpcServiceUpdate(), user_email=user["email"], token_teams=["team-a"], user_context=user)


async def test_metadata_can_be_replaced_and_cleared(grpc_world):
    """Support explicit metadata replacement and removal without returning values."""
    db, service, user = grpc_world
    kwargs = {"user_email": user["email"], "token_teams": ["team-a"], "user_context": user}
    replaced = await service.update_service(db, _SERVICE_A, GrpcServiceUpdate(grpc_metadata={"x-custom": "new-lab-value"}), **kwargs)
    assert replaced.grpc_metadata == {"x-custom": "*****"}
    assert db.get(DbGrpcService, _SERVICE_A).grpc_metadata == {"x-custom": "new-lab-value"}
    cleared = await service.update_service(db, _SERVICE_A, GrpcServiceUpdate(grpc_metadata={}), **kwargs)
    assert cleared.grpc_metadata == {}
    assert db.get(DbGrpcService, _SERVICE_A).grpc_metadata == {}


async def test_invalid_target_does_not_change_storage(grpc_world):
    """Validate the new target before changing the service."""
    db, service, user = grpc_world
    with pytest.raises(GrpcServiceError):
        await service.update_service(db, _SERVICE_A, GrpcServiceUpdate(target="unix:/tmp/grpc.sock"), user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert db.get(DbGrpcService, _SERVICE_A).target == "93.184.215.14:443"


@pytest.mark.parametrize("context", [None, {"email": "b@example.com"}])
async def test_visible_service_requires_matching_caller_context(grpc_world, context):
    """Reject absent or mismatched permission contexts before changing a visible service."""
    db, service, user = grpc_world
    with pytest.raises(PermissionError):
        await service.update_service(db, _SERVICE_A, GrpcServiceUpdate(description="denied"), user_email=user["email"], token_teams=["team-a"], user_context=context)
    unchanged = db.get(DbGrpcService, _SERVICE_A)
    assert unchanged.description is None
    assert unchanged.version == 1


async def test_public_only_scope_cannot_create_team_service(grpc_world):
    """Reject team placement even when the session's DB role grants management permission."""
    db, service, user = grpc_world
    body = GrpcServiceCreate(name="denied-service", target="93.184.215.14:443", team_id="team-a", reflection_enabled=False)
    with pytest.raises(PermissionError):
        await service.register_service(db, body, user_email=user["email"], token_teams=[], user_context=user)
    assert db.execute(select(DbGrpcService).where(DbGrpcService.name == body.name)).scalar_one_or_none() is None


async def test_revoked_membership_cannot_create_team_service(grpc_world):
    """Reject stale team scope when the caller's membership no longer exists."""
    db, service, user = grpc_world
    db.execute(delete(EmailTeamMember).where(EmailTeamMember.user_email == user["email"]))
    db.commit()
    body = GrpcServiceCreate(name="denied-service", target="93.184.215.14:443", team_id="team-a", reflection_enabled=False)
    with pytest.raises(PermissionError):
        await service.register_service(db, body, user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert db.execute(select(DbGrpcService).where(DbGrpcService.name == body.name)).scalar_one_or_none() is None


@pytest.mark.parametrize("update", [{"grpc_metadata": None}, {"grpc_metadata": {"unknown-header": "*****"}}, {"tls_cert_path": "/tmp/untrusted-grpc.pem"}, {"tls_key_path": "/tmp/untrusted-grpc.key"}])
async def test_invalid_configuration_preserves_service(grpc_world, update):
    """Reject invalid metadata and TLS paths without changing stored configuration."""
    db, service, user = grpc_world
    with pytest.raises(GrpcServiceError):
        await service.update_service(db, _SERVICE_A, GrpcServiceUpdate(**update), user_email=user["email"], token_teams=["team-a"], user_context=user)
    unchanged = db.get(DbGrpcService, _SERVICE_A)
    assert unchanged.grpc_metadata == {"authorization": "lab-value"}
    assert unchanged.tls_cert_path is None
    assert unchanged.tls_key_path is None
    assert unchanged.version == 1


async def test_configured_mask_preserves_all_metadata(grpc_world, monkeypatch):
    """Use the operator's mask for both read responses and update preservation."""
    db, service, user = grpc_world
    monkeypatch.setattr("mcpgateway.config.settings.masked_auth_value", "<redacted>")
    row = db.get(DbGrpcService, _SERVICE_A)
    row.grpc_metadata = {"authorization": "lab-value", "x-region": "west"}
    db.commit()
    read = await service.get_service(db, row.id, user_email=user["email"], token_teams=["team-a"])
    assert read.grpc_metadata == {"authorization": "<redacted>", "x-region": "<redacted>"}
    await service.update_service(db, row.id, GrpcServiceUpdate(grpc_metadata=read.grpc_metadata), user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert row.grpc_metadata == {"authorization": "lab-value", "x-region": "west"}
    with pytest.raises(GrpcServiceError):
        await service.update_service(db, row.id, GrpcServiceUpdate(grpc_metadata={"missing": "<redacted>"}), user_email=user["email"], token_teams=["team-a"], user_context=user)


@pytest.mark.parametrize("metadata", ["headers", ["authorization"]])
async def test_metadata_read_rejects_non_mapping(grpc_world, metadata):
    """Reject malformed stored metadata instead of iterating strings or lists."""
    # Third-Party
    from pydantic import ValidationError

    # First-Party
    from mcpgateway.schemas import GrpcServiceRead

    db, service, user = grpc_world
    read = await service.get_service(db, _SERVICE_A, user_email=user["email"], token_teams=["team-a"])
    payload = read.model_dump() | {"grpc_metadata": metadata}
    with pytest.raises(ValidationError, match="metadata must be an object"):
        GrpcServiceRead.model_validate(payload)


@pytest.mark.parametrize("grant_scope", ["global", "personal"])
async def test_teamless_management_requires_global_or_personal_grant(grpc_world, grant_scope):
    """Deny a team grant on team-less services and allow an explicit global grant."""
    db, service, user = grpc_world
    row = db.get(DbGrpcService, _SERVICE_A)
    row.team_id = None
    row.visibility = "public"
    db.commit()
    kwargs = {"user_email": user["email"], "token_teams": ["team-a"], "user_context": user}
    body = GrpcServiceCreate(name="teamless", target="93.184.215.14:443", reflection_enabled=False)
    with pytest.raises(PermissionError):
        await service.register_service(db, body, **kwargs)
    with pytest.raises(PermissionError):
        await service.update_service(db, row.id, GrpcServiceUpdate(), **kwargs)
    role = Role(name="grpc-grant", scope=grant_scope, permissions=["admin.grpc"], created_by=user["email"])
    db.add(role)
    db.flush()
    db.add(UserRole(user_email=user["email"], role_id=role.id, scope=grant_scope, granted_by=user["email"]))
    db.commit()
    created = await service.register_service(db, body, **kwargs)
    assert created.team_id is None
    updated = await service.update_service(db, row.id, GrpcServiceUpdate(description="global grant"), **kwargs)
    assert updated.description == "global grant"


async def test_platform_admin_visibility_preserves_private_boundary(grpc_world):
    """Allow a granted platform admin across teams without exposing another owner's private service."""
    db, service, user = grpc_world
    db.execute(select(EmailUser).where(EmailUser.email == user["email"])).scalar_one().is_admin = True
    role = Role(name="global-grpc", scope="global", permissions=["admin.grpc"], created_by=user["email"])
    db.add(role)
    db.flush()
    db.add(UserRole(user_email=user["email"], role_id=role.id, scope="global", granted_by=user["email"]))
    db.commit()
    user.update(is_admin=True, token_teams=None)
    kwargs = {"user_email": user["email"], "token_teams": None, "user_context": user}
    for service_id in (_SERVICE_A, _SERVICE_B):
        updated = await service.update_service(db, service_id, GrpcServiceUpdate(description="authorized admin"), **kwargs)
        assert updated.description == "authorized admin"
    db.get(DbGrpcService, _SERVICE_B).visibility = "private"
    db.commit()
    with pytest.raises(GrpcServiceNotFoundError):
        await service.update_service(db, _SERVICE_B, GrpcServiceUpdate(), **kwargs)


async def test_admin_flag_does_not_replace_team_permission(grpc_world):
    """Require a stored-team grant even when the caller's DB admin flag is true."""
    db, service, user = grpc_world
    db.execute(select(EmailUser).where(EmailUser.email == user["email"])).scalar_one().is_admin = True
    db.commit()
    user.update(is_admin=True, token_teams=None)
    with pytest.raises(PermissionError):
        await service.update_service(db, _SERVICE_B, GrpcServiceUpdate(), user_email=user["email"], token_teams=None, user_context=user)


@pytest.mark.parametrize("operation", ["create", "update", "state", "reflect", "delete"])
async def test_management_checks_the_stored_team(grpc_world, operation):
    """Keep the service permission check authoritative for each mutation."""
    db, service, user = grpc_world
    kwargs = {"user_email": user["email"], "token_teams": ["team-a"], "user_context": user}
    with patch.object(service, "_require_management_permission", wraps=service._require_management_permission) as check:
        if operation == "create":
            body = GrpcServiceCreate(name="new-service", target="93.184.215.14:443", team_id="team-a", reflection_enabled=False)
            await service.register_service(db, body, **kwargs)
        elif operation == "update":
            await service.update_service(db, _SERVICE_A, GrpcServiceUpdate(), **kwargs)
        elif operation == "state":
            await service.set_service_state(db, _SERVICE_A, False, **kwargs)
        elif operation == "reflect":
            with patch.object(service, "_perform_reflection", new_callable=AsyncMock):
                await service.reflect_service(db, _SERVICE_A, **kwargs)
        else:
            await service.delete_service(db, _SERVICE_A, **kwargs)
            assert db.get(DbGrpcService, _SERVICE_A) is None
        check.assert_awaited_once_with(db, user["email"], user, "team-a")


def test_grpc_resource_team_resolution_is_explicit(grpc_world):
    """Resolve service IDs only for routes that declare the gRPC resource type."""
    # First-Party
    from mcpgateway.middleware.rbac import _derive_team_from_resource

    db, _service, _user = grpc_world
    assert _derive_team_from_resource({"service_id": _SERVICE_B}, db, resource_type="grpc_service") == "team-b"
    assert _derive_team_from_resource({"service_id": "missing"}, db, resource_type="grpc_service") is None
    assert _derive_team_from_resource({"service_id": _SERVICE_B}, db) is None


async def test_grpc_payload_team_resolution_is_explicit(grpc_world):
    """Keep generic service payloads out of team inference on unrelated routes."""
    # First-Party
    from mcpgateway.middleware.rbac import _derive_team_from_payload

    body = GrpcServiceCreate(name="test-service", target="93.184.215.14:443", team_id="team-a")
    assert await _derive_team_from_payload({"service": body}, resource_type="grpc_service") == "team-a"
    assert await _derive_team_from_payload({"service": body}) is None


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/admin/grpc/" + _SERVICE_A, "ALLOWED"),
        ("/v1/admin/grpc/" + _SERVICE_A, "ALLOWED"),
        ("/admin/grpc/" + "c" * 32, "NOT_FOUND"),
        ("/admin/grpc/" + _SERVICE_A + "suffix", "NOT_FOUND"),
        ("/admin/grpc", "ALLOWED"),
    ],
)
def test_grpc_middleware_route_boundaries(grpc_world, path, expected):
    """Handle own-team, absent, aliased, and collection paths consistently."""
    # First-Party
    from mcpgateway.middleware.token_scoping import TokenScopingMiddleware

    db, _service, user = grpc_world
    middleware = TokenScopingMiddleware()  # type: ignore[no-untyped-call]
    result = middleware._check_resource_team_ownership(path, ["team-a"], db=db, _user_email=user["email"], method="PUT")
    assert result.name == expected


@pytest.mark.parametrize("service_id", ["B" * 32, "legacy-Service_1266"])
def test_grpc_middleware_checks_legacy_ids(grpc_world, service_id):
    """Apply ownership checks to uppercase and non-hex service IDs."""
    # First-Party
    from mcpgateway.middleware.token_scoping import ResourceOwnershipResult, TokenScopingMiddleware

    db, _service, user = grpc_world
    db.add(DbGrpcService(id=service_id, name=service_id, slug=service_id, target="93.184.215.14:443", team_id="team-b", owner_email="b@example.com", visibility="team", reflection_enabled=False))
    db.commit()
    middleware = TokenScopingMiddleware()  # type: ignore[no-untyped-call]
    assert middleware._check_resource_team_ownership(f"/admin/grpc/{service_id}", ["team-a"], db=db, _user_email=user["email"], method="PUT") is ResourceOwnershipResult.DENIED


async def test_reflection_validation_preserves_reachability(grpc_world):
    """Return a configuration error before reflection changes runtime status."""
    # First-Party
    from mcpgateway.utils.grpc_validation import GrpcServiceValidationError

    db, service, user = grpc_world
    row = db.get(DbGrpcService, _SERVICE_A)
    row.target = "unix:/tmp/blocked-grpc.sock"
    row.reachable = True
    db.commit()
    with pytest.raises(GrpcServiceValidationError):
        await service.reflect_service(db, row.id, user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert row.reachable is True


@pytest.mark.parametrize("token_teams", [None, ["team-a"]])
async def test_absent_identity_has_public_only_visibility(grpc_world, token_teams):
    """Keep team services hidden when a direct caller supplies no identity."""
    db, service, _user = grpc_world
    db.get(DbGrpcService, _SERVICE_A).visibility = "public"
    db.commit()
    rows, _ = await service.list_services(db, user_email=None, token_teams=token_teams)
    assert [row.id for row in rows] == [_SERVICE_A]
    with pytest.raises(GrpcServiceNotFoundError):
        await service.get_service(db, _SERVICE_B, user_email=None, token_teams=token_teams)


@pytest.mark.parametrize("context", [None, {"email": "b@example.com"}])
async def test_registration_requires_verified_context(grpc_world, context):
    """Reject absent or mismatched identities before registration creates a row."""
    db, service, user = grpc_world
    body = GrpcServiceCreate(name="denied-registration", target="93.184.215.14:443", team_id="team-a", reflection_enabled=False)
    with pytest.raises(PermissionError):
        await service.register_service(db, body, user_email=user["email"], token_teams=["team-a"], user_context=context)
    assert db.execute(select(DbGrpcService).where(DbGrpcService.name == body.name)).scalar_one_or_none() is None


@pytest.fixture
async def cached_grpc_tool(grpc_world, monkeypatch):
    """Cache a public child tool globally and under a virtual server alias."""
    # First-Party
    from mcpgateway.cache.tool_lookup_cache import ToolLookupCache

    db, _service, user = grpc_world
    row = db.get(DbGrpcService, _SERVICE_A)
    row.visibility = "public"
    tool = Tool(original_name="cache.Echo.Call", custom_name="cache.Echo.Call", input_schema={}, grpc_service_id=row.id, visibility="public", team_id=row.team_id, owner_email=user["email"])
    server = Server(name="cache-server", tools=[tool])
    db.add(server)
    db.commit()
    cache = ToolLookupCache()
    cache._enabled = True
    cache._l2_enabled = False
    monkeypatch.setattr("mcpgateway.cache.tool_lookup_cache.tool_lookup_cache", cache)
    payload = {"tool": {"id": tool.id, "visibility": "public"}}
    await cache.set(tool.name, payload)
    await cache.set("server-alias", payload, server_id=server.id)
    await cache.set_negative(tool.name, "missing", "caller-scope")
    return cache, tool.name, tool.id, server.id


@pytest.mark.parametrize("operation", ["team", "private", "delete", "reflection"])
async def test_grpc_mutation_invalidates_invocation_caches(grpc_world, cached_grpc_tool, operation):
    """Remove global, aliased, and negative lookups after child tools change."""
    db, service, user = grpc_world
    cache, name, tool_id, server_id = cached_grpc_tool
    kwargs = {"user_email": user["email"], "token_teams": ["team-a"], "user_context": user}
    assert await cache.get(name) is not None
    assert await cache.get("server-alias", server_id=server_id) is not None
    if operation in ("team", "private"):
        await service.update_service(db, _SERVICE_A, GrpcServiceUpdate(visibility=operation), **kwargs)
        assert db.get(Tool, tool_id).visibility == operation
    elif operation == "delete":
        await service.delete_service(db, _SERVICE_A, **kwargs)
    else:
        pytest.importorskip("grpc")
        pytest.importorskip("grpc_reflection")
        with patch("mcpgateway.services.grpc_service.grpc.insecure_channel"), patch("mcpgateway.services.grpc_service.reflection_pb2_grpc.ServerReflectionStub") as stub:
            stub.return_value.ServerReflectionInfo.return_value = iter([])
            await service.reflect_service(db, _SERVICE_A, **kwargs)
        assert db.get(Tool, tool_id) is None
    assert await cache.get(name) is None
    assert await cache.get("server-alias", server_id=server_id) is None
    assert await cache.get_negative(name, "caller-scope") is None


async def test_failed_grpc_commit_preserves_invocation_cache(grpc_world, cached_grpc_tool):
    """Keep cached payloads when the visibility transaction fails."""
    db, service, user = grpc_world
    cache, name, _tool_id, server_id = cached_grpc_tool
    with patch.object(db, "commit", side_effect=RuntimeError("commit failed")):
        with pytest.raises(RuntimeError, match="commit failed"):
            await service.update_service(db, _SERVICE_A, GrpcServiceUpdate(visibility="private"), user_email=user["email"], token_teams=["team-a"], user_context=user)
    db.rollback()
    assert await cache.get(name) is not None
    assert await cache.get("server-alias", server_id=server_id) is not None


async def test_reflection_clears_negative_cache_for_new_tool(grpc_world, cached_grpc_tool):
    """Allow newly reflected tools to replace previously cached missing results."""
    pytest.importorskip("grpc")
    pytest.importorskip("grpc_reflection")
    db, service, user = grpc_world
    cache, _name, _tool_id, _server_id = cached_grpc_tool
    new_tool = Tool(original_name="new-call", custom_name="new-call", input_schema={}, grpc_service_id=_SERVICE_A, visibility="public")
    await cache.set_negative("new-call", "missing", "caller-scope")
    with (
        patch("mcpgateway.services.grpc_service.grpc.insecure_channel"),
        patch("mcpgateway.services.grpc_service.reflection_pb2_grpc.ServerReflectionStub") as stub,
        patch.object(service, "_sync_tools_from_reflection", side_effect=lambda _db, _service: db.add(new_tool)),
    ):
        stub.return_value.ServerReflectionInfo.return_value = iter([])
        await service.reflect_service(db, _SERVICE_A, user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert new_tool.name == "new-call"
    assert await cache.get_negative("new-call", "caller-scope") is None
