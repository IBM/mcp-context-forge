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
from mcpgateway.db import Role, UserRole
from mcpgateway.schemas import GrpcServiceCreate, GrpcServiceUpdate
from mcpgateway.services.grpc_service import GrpcService, GrpcServiceNotFoundError
from mcpgateway.services.permission_service import PermissionService
from mcpgateway.utils.grpc_validation import GrpcServiceError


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
                    id=f"service-{suffix}",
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
                await service.get_service(db, "service-b", **kwargs)
            elif operation == "update":
                await service.update_service(db, "service-b", GrpcServiceUpdate(target="93.184.215.15:443"), user_context=user, **kwargs)
            elif operation in ("state", "toggle"):
                await service.set_service_state(db, "service-b", False if operation == "state" else None, user_context=user, **kwargs)
            elif operation == "delete":
                await service.delete_service(db, "service-b", user_context=user, **kwargs)
            elif operation == "reflect":
                await service.reflect_service(db, "service-b", user_context=user, **kwargs)
            else:
                await service.get_service_methods(db, "service-b", **kwargs)
        reflect.assert_not_awaited()
    victim = db.get(DbGrpcService, "service-b")
    assert victim.target == "93.184.215.14:443"
    assert victim.enabled is True
    assert victim.version == 1


@pytest.mark.parametrize("team_id,expected", [(None, ["service-a"]), ("team-a", ["service-a"]), ("team-b", [])])
async def test_list_filters_without_optional_team_parameter(grpc_world, team_id, expected):
    """Apply token scope before an optional team filter."""
    db, service, user = grpc_world
    rows, _ = await service.list_services(db, user_email=user["email"], token_teams=["team-a"], team_id=team_id)
    assert sorted(row.id for row in rows) == expected


async def test_empty_update_masks_metadata_and_preserves_storage(grpc_world):
    """Return masked metadata without changing the stored value."""
    db, service, user = grpc_world
    result = await service.update_service(db, "service-a", GrpcServiceUpdate(), user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert "lab-value" not in result.model_dump_json()
    assert result.grpc_metadata == {"authorization": "*****"}
    assert db.get(DbGrpcService, "service-a").grpc_metadata == {"authorization": "lab-value"}
    await service.update_service(db, "service-a", GrpcServiceUpdate(grpc_metadata=result.grpc_metadata), user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert db.get(DbGrpcService, "service-a").grpc_metadata == {"authorization": "lab-value"}


async def test_public_visibility_does_not_grant_mutation_permission(grpc_world):
    """Reject mutations of another team's public service."""
    db, service, user = grpc_world
    db.get(DbGrpcService, "service-b").visibility = "public"
    db.commit()
    with pytest.raises(PermissionError):
        await service.update_service(db, "service-b", GrpcServiceUpdate(), user_email=user["email"], token_teams=["team-a"], user_context=user)


async def test_same_team_without_capability_cannot_mutate(grpc_world):
    """Require the management capability independently of visibility."""
    db, service, user = grpc_world
    db.execute(select(UserRole)).scalar_one().is_active = False
    db.commit()
    with pytest.raises(PermissionError):
        await service.set_service_state(db, "service-a", False, user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert db.get(DbGrpcService, "service-a").enabled is True


async def test_missing_context_cannot_mutate(grpc_world):
    """Deny a direct service mutation without an authenticated principal."""
    db, service, _user = grpc_world
    with pytest.raises((PermissionError, GrpcServiceNotFoundError)):
        await service.update_service(db, "service-a", GrpcServiceUpdate())


async def test_authorized_state_and_reflection_keep_metadata_masked(grpc_world):
    """Allow same-team management without disclosing metadata."""
    db, service, user = grpc_world
    kwargs = {"user_email": user["email"], "token_teams": ["team-a"], "user_context": user}
    result = await service.set_service_state(db, "service-a", None, **kwargs)
    assert result.enabled is False
    assert "lab-value" not in result.model_dump_json()
    with patch.object(service, "_perform_reflection", new_callable=AsyncMock) as reflect:
        result = await service.reflect_service(db, "service-a", **kwargs)
        reflect.assert_awaited_once()
    assert "lab-value" not in result.model_dump_json()


@pytest.mark.parametrize("visibility", ["team", "private", "public"])
async def test_public_only_scope_has_no_private_or_team_access(grpc_world, visibility):
    """Suppress owner access for public-only scope."""
    db, service, user = grpc_world
    db.get(DbGrpcService, "service-a").visibility = visibility
    db.commit()
    rows, _ = await service.list_services(db, user_email=user["email"], token_teams=[])
    assert [row.id for row in rows] == (["service-a"] if visibility == "public" else [])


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
    victim = db.get(DbGrpcService, "service-b")
    victim.id = "b" * 32
    db.commit()
    middleware = TokenScopingMiddleware()  # type: ignore[no-untyped-call]
    result = middleware._check_resource_team_ownership(f"/admin/grpc/{victim.id}{suffix}", ["team-a"], db=db, _user_email=user["email"], method=method)
    assert result is ResourceOwnershipResult.DENIED


async def test_narrowed_session_cannot_manage_another_membership(grpc_world):
    """Keep another DB membership outside a narrowed session's visibility scope."""
    db, service, user = grpc_world
    db.add(EmailTeamMember(team_id="team-b", user_email=user["email"]))
    db.commit()
    with pytest.raises(GrpcServiceNotFoundError):
        await service.update_service(db, "service-b", GrpcServiceUpdate(), user_email=user["email"], token_teams=["team-a"], user_context=user)


async def test_metadata_can_be_replaced_and_cleared(grpc_world):
    """Support explicit metadata replacement and removal without returning values."""
    db, service, user = grpc_world
    kwargs = {"user_email": user["email"], "token_teams": ["team-a"], "user_context": user}
    replaced = await service.update_service(db, "service-a", GrpcServiceUpdate(grpc_metadata={"x-custom": "new-lab-value"}), **kwargs)
    assert replaced.grpc_metadata == {"x-custom": "*****"}
    assert db.get(DbGrpcService, "service-a").grpc_metadata == {"x-custom": "new-lab-value"}
    cleared = await service.update_service(db, "service-a", GrpcServiceUpdate(grpc_metadata={}), **kwargs)
    assert cleared.grpc_metadata == {}
    assert db.get(DbGrpcService, "service-a").grpc_metadata == {}


async def test_invalid_target_does_not_change_storage(grpc_world):
    """Validate the new target before changing the service."""
    db, service, user = grpc_world
    with pytest.raises(GrpcServiceError):
        await service.update_service(db, "service-a", GrpcServiceUpdate(target="unix:/tmp/grpc.sock"), user_email=user["email"], token_teams=["team-a"], user_context=user)
    assert db.get(DbGrpcService, "service-a").target == "93.184.215.14:443"


@pytest.mark.parametrize("context", [None, {"email": "b@example.com"}])
async def test_visible_service_requires_matching_caller_context(grpc_world, context):
    """Reject absent or mismatched permission contexts before changing a visible service."""
    db, service, user = grpc_world
    with pytest.raises(PermissionError):
        await service.update_service(db, "service-a", GrpcServiceUpdate(description="denied"), user_email=user["email"], token_teams=["team-a"], user_context=context)
    unchanged = db.get(DbGrpcService, "service-a")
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
        await service.update_service(db, "service-a", GrpcServiceUpdate(**update), user_email=user["email"], token_teams=["team-a"], user_context=user)
    unchanged = db.get(DbGrpcService, "service-a")
    assert unchanged.grpc_metadata == {"authorization": "lab-value"}
    assert unchanged.tls_cert_path is None
    assert unchanged.tls_key_path is None
    assert unchanged.version == 1
