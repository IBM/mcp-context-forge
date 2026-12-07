# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/routers/test_rbac_role_privilege_escalation.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Deny-path regression tests for role management authorization.

Role create/update/delete need ``admin.user_management``. Every role write, assignment and
revocation also needs the caller to hold each effective permission (own and inherited) of the
role it touches. Users with only ``admin.security_audit`` or ``admin.system_config`` must not
change roles.

The tests use a temporary SQLite database, real default roles, real users and session tokens
from ``create_access_token()``, the function behind ``POST /auth/email/login``. The autouse allow-all ``PermissionService`` mock is replaced with
the real class. Other test modules import the routers with no-op RBAC decorators, so the fixture
loads fresh copies of the RBAC and compliance routers with the real decorators.
"""

# Future
from __future__ import annotations

# Standard
import asyncio
from dataclasses import dataclass
import importlib.util
import sys
from typing import Any, Dict, List, Optional

# Third-Party
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
import mcpgateway.db as db_mod
from mcpgateway.services.permission_service import PermissionService as RealPermissionService

P = "root@example.com"  # platform admin
X = "auditor@example.com"  # admin.security_audit only
C = "configurer@example.com"  # admin.system_config only
U = "usermgr@example.com"  # admin.user_management + tools.read
M = "member@example.com"  # no custom role
PW = "Zq8#Lm4RtV1ct1mP@ssXy7"  # pragma: allowlist secret
V1 = "/v1/rbac"


def _fresh_router(module_name: str):
    """Load ``module_name`` outside ``sys.modules`` so its decorators bind to the real RBAC functions."""
    spec = importlib.util.find_spec(module_name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.router


@dataclass
class Env:
    """Test environment handle."""

    client: TestClient
    factory: Any
    roles: Dict[str, str]

    @staticmethod
    def h(token: str) -> Dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def session(self, email: str) -> str:
        # First-Party
        from mcpgateway.routers.email_auth import create_access_token

        with self.factory() as db:
            user = db.execute(select(db_mod.EmailUser).where(db_mod.EmailUser.email == email)).scalar_one()
            return asyncio.run(create_access_token(user))[0]

    def create_role(self, email: str, name: str, perms: List[str], inherits_from: Optional[str] = None):
        body = {"name": name, "description": "t", "scope": "global", "permissions": perms}
        if inherits_from:
            body["inherits_from"] = inherits_from
        return self.client.post(f"{V1}/roles", headers=self.h(self.session(email)), json=body)

    def put_role(self, email: str, role: str, body: Dict[str, Any]):
        return self.client.put(f"{V1}/roles/{self.roles[role]}", headers=self.h(self.session(email)), json=body)

    def delete_role(self, email: str, role: str):
        return self.client.delete(f"{V1}/roles/{self.roles[role]}", headers=self.h(self.session(email)))

    def assign(self, email: str, target: str, role: str):
        return self.client.post(f"{V1}/users/{target}/roles", headers=self.h(self.session(email)), json={"role_id": self.roles[role], "scope": "global"})

    def revoke(self, email: str, target: str, role: str):
        return self.client.delete(f"{V1}/users/{target}/roles/{self.roles[role]}", headers=self.h(self.session(email)), params={"scope": "global"})

    def list_roles(self, email: str):
        return self.client.get(f"{V1}/roles", headers=self.h(self.session(email)))

    def role_row(self, role: str) -> Optional[Dict[str, Any]]:
        with self.factory() as db:
            row = db.get(db_mod.Role, self.roles[role])
            return None if row is None else {"permissions": sorted(row.permissions), "inherits_from": row.inherits_from}


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Build the app against a fresh database with P, X, C, U and M."""
    # First-Party
    from mcpgateway.bootstrap_db import bootstrap_default_roles
    from mcpgateway.cache.auth_cache import auth_cache
    from mcpgateway.config import settings
    from mcpgateway.services.email_auth_service import EmailAuthService

    engine = create_engine(f"sqlite:///{tmp_path / 'roleesc.db'}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    factory = sessionmaker(class_=db_mod.ResilientSession, autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)

    original_sl, original_engine = db_mod.SessionLocal, db_mod.engine
    for name, mod in list(sys.modules.items()):
        if name.startswith("mcpgateway") and mod is not None:
            if getattr(mod, "SessionLocal", None) is original_sl:
                monkeypatch.setattr(mod, "SessionLocal", factory)
            if getattr(mod, "engine", None) is original_engine:
                monkeypatch.setattr(mod, "engine", engine)
    db_mod.Base.metadata.create_all(bind=engine)

    monkeypatch.setattr("mcpgateway.middleware.rbac.PermissionService", RealPermissionService)
    monkeypatch.setattr(settings, "platform_admin_email", P)
    monkeypatch.setattr(settings, "auth_required", True)

    for attr in ("_user_cache", "_team_cache", "_revocation_cache", "_context_cache", "_role_cache", "_teams_list_cache", "_team_objects_cache"):
        getattr(auth_cache, attr).clear()
    auth_cache._revoked_jtis.clear()  # pylint: disable=protected-access

    async def seed():
        with factory() as db:
            await EmailAuthService(db).create_user(P, PW, "Root", is_admin=True, skip_password_validation=True)
        with engine.connect() as conn:
            await bootstrap_default_roles(conn)
        for email in (X, C, U, M):
            with factory() as db:
                await EmailAuthService(db).create_user(email, PW, email.split("@", maxsplit=1)[0], skip_password_validation=True)

    asyncio.run(seed())
    app = FastAPI()
    app.include_router(_fresh_router("mcpgateway.routers.rbac"), prefix="/v1")
    app.include_router(_fresh_router("mcpgateway.routers.compliance_router"), prefix="/v1")
    e = Env(TestClient(app, raise_server_exceptions=False), factory, {})

    with factory() as db:
        e.roles["platform_admin"] = db.execute(select(db_mod.Role.id).where(db_mod.Role.name == "platform_admin")).scalar_one()

    for name, perms, holder in (
        ("OwnedAuditViewer", ["admin.security_audit"], X),
        ("ConfigDelegate", ["admin.system_config"], C),
        ("UserManager", ["admin.user_management", "tools.read"], U),
        ("OtherCustom", ["tools.read"], None),
        ("Wildcard", ["*"], None),
    ):
        r = e.create_role(P, name, perms)
        assert r.status_code == 200, f"setup: create role {name}: {r.status_code} {r.text}"
        e.roles[name] = r.json()["id"]
        if holder:
            r = e.assign(P, holder, name)
            assert r.status_code == 200, f"setup: assign {name}: {r.status_code} {r.text}"
    yield e
    engine.dispose()


# ----------------------------------------------------------------------------------------------- reported escalation


def test_control_audit_delegate_has_no_user_management(env):
    r = env.client.get(f"{V1}/my/permissions", headers=env.h(env.session(X)))
    assert r.status_code == 200
    assert "admin.security_audit" in r.json()
    assert "*" not in r.json() and "admin.user_management" not in r.json()
    assert env.list_roles(X).status_code == 403


def test_audit_delegate_cannot_rewrite_own_role_to_wildcard(env):
    r = env.put_role(X, "OwnedAuditViewer", {"permissions": ["*"]})
    assert r.status_code == 403
    assert env.role_row("OwnedAuditViewer")["permissions"] == ["admin.security_audit"]


def test_audit_delegate_wildcard_chain_stays_closed(env):
    env.put_role(X, "OwnedAuditViewer", {"permissions": ["*"]})
    assert env.list_roles(X).status_code == 403
    assert env.assign(X, M, "OwnedAuditViewer").status_code == 403
    assert env.list_roles(M).status_code == 403


@pytest.mark.parametrize("delegate,own_role", [(X, "OwnedAuditViewer"), (C, "ConfigDelegate")])
def test_partial_admin_cannot_write_roles(env, delegate, own_role):
    assert env.put_role(delegate, own_role, {"permissions": ["admin.user_management"]}).status_code == 403
    assert env.create_role(delegate, "Minted", ["*"]).status_code == 403
    assert env.delete_role(delegate, "OtherCustom").status_code == 403
    assert env.role_row("OtherCustom") is not None


def test_plain_member_cannot_write_roles(env):
    assert env.put_role(M, "OwnedAuditViewer", {"permissions": ["*"]}).status_code == 403
    assert env.create_role(M, "Minted", ["tools.read"]).status_code == 403


# ----------------------------------------------------------------------------------------------- containment


def test_user_manager_cannot_create_role_beyond_own_permissions(env):
    assert env.create_role(U, "Minted", ["*"]).status_code == 403
    assert env.create_role(U, "Minted", ["tools.execute"]).status_code == 403
    assert env.create_role(U, "Minted", ["tools.read"]).status_code == 200


def test_user_manager_cannot_inherit_from_platform_admin(env):
    assert env.create_role(U, "Inheritor", ["tools.read"], inherits_from=env.roles["platform_admin"]).status_code == 403
    r = env.put_role(U, "UserManager", {"inherits_from": env.roles["platform_admin"]})
    assert r.status_code == 403
    assert env.role_row("UserManager")["inherits_from"] is None


def test_user_manager_cannot_add_permission_it_lacks(env):
    assert env.put_role(U, "UserManager", {"permissions": ["admin.user_management", "tools.read", "tools.execute"]}).status_code == 403
    assert env.role_row("UserManager")["permissions"] == ["admin.user_management", "tools.read"]


def test_user_manager_can_edit_contained_role(env):
    r = env.put_role(U, "OtherCustom", {"description": "edited"})
    assert r.status_code == 200, r.text


def test_user_manager_cannot_modify_or_delete_stronger_role(env):
    assert env.put_role(U, "Wildcard", {"permissions": ["tools.read"]}).status_code == 403
    assert env.put_role(U, "Wildcard", {"is_active": False}).status_code == 403
    assert env.delete_role(U, "Wildcard").status_code == 403
    assert env.role_row("Wildcard")["permissions"] == ["*"]


def test_user_manager_cannot_assign_or_revoke_stronger_role(env):
    assert env.assign(U, M, "Wildcard").status_code == 403
    assert env.revoke(U, P, "platform_admin").status_code == 403
    assert env.assign(U, M, "OtherCustom").status_code == 200


def test_platform_admin_full_role_lifecycle(env):
    r = env.create_role(P, "AdminMade", ["*"])
    assert r.status_code == 200
    env.roles["AdminMade"] = r.json()["id"]
    assert env.put_role(P, "AdminMade", {"permissions": ["*", "tools.read"]}).status_code == 200
    assert env.assign(P, M, "AdminMade").status_code == 200
    assert env.revoke(P, M, "AdminMade").status_code == 200
    assert env.delete_role(P, "AdminMade").status_code == 200


# ----------------------------------------------------------------------------------------------- other admin-class routes


@pytest.mark.parametrize("email,expected", [(X, 200), (C, 403), (U, 403), (M, 403), (P, 200)])
def test_compliance_requires_security_audit(env, email, expected):
    r = env.client.get("/v1/compliance/frameworks", headers=env.h(env.session(email)))
    assert r.status_code == expected, r.text
