# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/routers/test_admin_export_team_scope.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Regression tests for team scoping on the Admin API export and passthrough-header routes.

A non-platform-admin Team A member holding a team-scoped custom role (``admin.system_config``, tools/prompts/gateways.read,
no ``admin.export``) must not export Team B configuration through ``/admin/export/selective`` or
``/admin/export/configuration``. The same member must not change the global ``GlobalConfig`` row through
``PUT /admin/config/passthrough-headers``.

The tests use the real ``mcpgateway.main.app`` with ``TestClient``, a temporary SQLite database, real default roles, a real
team-scoped role, and real tokens (session JWT and single-team API token). The admin router is mounted by the
``main_app_with_admin_api`` fixture. The allow-all ``MockPermissionService`` is reverted to the real ``PermissionService``.
"""

# Future
from __future__ import annotations

# Standard
import asyncio
import sys
from typing import Any, Dict, Optional

# Third-Party
from fastapi.testclient import TestClient
import jwt
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
import mcpgateway.db as db_mod
from mcpgateway.services.permission_service import PermissionService as RealPermissionService
from mcpgateway.services.prompt_service import PromptService
from mcpgateway.services.role_service import RoleService
from mcpgateway.services.team_management_service import TeamManagementService
from mcpgateway.bootstrap_db import bootstrap_default_roles
from mcpgateway.cache.auth_cache import auth_cache
from mcpgateway.config import settings
from mcpgateway.schemas import PromptCreate, ToolCreate
from mcpgateway.services.email_auth_service import EmailAuthService
from mcpgateway.services.tool_service import ToolService
from mcpgateway.utils.services_auth import encode_auth

# Local
from tests.helpers.auth import make_test_jwt

ROOT = "root@example.com"
ALICE = "alice@example.com"  # owner of Team A
ATTACKER = "attacker@example.com"  # plain member of Team A + team-scoped custom role
BOB = "bob@example.com"  # owner of Team B, creates the secret rows
MEMBERB = "memberb@example.com"  # plain member of Team B, no custom role
PW = "Zq8#Lm4RtV1ct1mP@ssXy7"  # pragma: allowlist secret

B_PRIV_PROMPT = "teamb-private-prompt"
B_PRIV_TEMPLATE = "TEAMB_PRIVATE_TEMPLATE_MARKER"
B_PRIV_TOOL_HDR = "TEAMB_PRIVATE_TOOL_HEADER_MARKER"
B_TEAM_PROMPT = "teamb-team-prompt"
B_TEAM_TEMPLATE = "TEAMB_TEAMVISIBLE_TEMPLATE_MARKER"
B_TEAM_TOOL_DESC = "TEAMB_TEAMVISIBLE_TOOL_DESC_MARKER"
B_GW_NAME = "teamb-gateway-marker"
B_GW_URL = "http://93.184.215.14:9/teamb-gw"
A_PROMPT = "teama-prompt"
A_PROMPT_MARK = "TEAMA_OWN_TEMPLATE_MARKER"
PT_NEW = "X-Marker-Header"
B_MARKERS = [B_PRIV_TEMPLATE, B_PRIV_TOOL_HDR, B_TEAM_TEMPLATE, B_TEAM_TOOL_DESC, B_GW_NAME]
ADMIN_PREFIXES = ["/admin", "/v1/admin"]


class Env:
    """Test environment holding the client, session factory, and seeded identifiers."""

    def __init__(self, client: TestClient, factory: Any):
        self.client, self.factory = client, factory
        self.team_a = self.team_b = ""
        self.b_priv_tool_id = ""
        self.b_gw_auth = ""

    @staticmethod
    def h(token: str) -> Dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def session(self, email: str) -> str:
        r = self.client.post("/auth/email/login", json={"email": email, "password": PW})
        assert r.status_code == 200, f"setup: login {email} -> {r.status_code} {r.text}"
        return r.json()["access_token"]

    def api_token(self, email: str, team_id: str) -> str:
        r = self.client.post("/tokens", headers=self.h(self.session(email)), json={"name": f"t-{email}-{team_id}", "team_id": team_id, "expires_in_days": 1})
        assert r.status_code == 201, f"setup: POST /tokens -> {r.status_code} {r.text}"
        return r.json()["access_token"]

    def passthrough(self) -> Optional[list]:
        with self.factory() as db:
            row = db.query(db_mod.GlobalConfig).first()
            return None if row is None else row.passthrough_headers

    def set_passthrough(self, value: list) -> None:
        with self.factory() as db:
            row = db.query(db_mod.GlobalConfig).first()
            if row is None:
                db.add(db_mod.GlobalConfig(passthrough_headers=value))
            else:
                row.passthrough_headers = value
            db.commit()


def _leaked(text: str) -> list:
    return [m for m in B_MARKERS if m in text]


@pytest.fixture
def env(monkeypatch, tmp_path, main_app_with_admin_api):
    engine = create_engine(f"sqlite:///{tmp_path / 'adm.db'}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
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
    monkeypatch.setattr(settings, "platform_admin_email", ROOT)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "smtp_enabled", False)
    for attr in ("_user_cache", "_team_cache", "_revocation_cache", "_context_cache", "_role_cache", "_teams_list_cache", "_team_objects_cache"):
        getattr(auth_cache, attr).clear()
    auth_cache._revoked_jtis.clear()  # pylint: disable=protected-access

    e = Env(TestClient(main_app_with_admin_api, raise_server_exceptions=False), factory)

    async def seed():
        with factory() as db:
            await EmailAuthService(db).create_user(ROOT, PW, "Root", is_admin=True, skip_password_validation=True)
        with engine.connect() as conn:
            await bootstrap_default_roles(conn)
        for email in (ALICE, ATTACKER, BOB, MEMBERB):
            with factory() as db:
                await EmailAuthService(db).create_user(email, PW, email.split("@")[0], skip_password_validation=True)
        with factory() as db:
            ts = TeamManagementService(db)
            e.team_a = (await ts.create_team("Team A", "A", ALICE, visibility="private")).id
            await ts.add_member_to_team(e.team_a, ATTACKER, "member", invited_by=ALICE)
        with factory() as db:
            ts = TeamManagementService(db)
            e.team_b = (await ts.create_team("Team B", "B", BOB, visibility="private")).id
            await ts.add_member_to_team(e.team_b, MEMBERB, "member", invited_by=BOB)
        with factory() as db:
            svc = RoleService(db)
            role = await svc.create_role(
                name="team_a_config_admin",
                description="team-scoped delegated admin",
                scope="team",
                permissions=["admin.system_config", "tools.read", "prompts.read", "gateways.read"],
                created_by=ROOT,
            )
            await svc.assign_role_to_user(ATTACKER, role.id, "team", e.team_a, granted_by=ROOT)
        with factory() as db:
            ps, ts_ = PromptService(), ToolService()
            await ps.register_prompt(
                db, PromptCreate(name=B_PRIV_PROMPT, description="b private", template=f"x {B_PRIV_TEMPLATE} {{{{a}}}}", arguments=[]), created_by=BOB, owner_email=BOB, team_id=e.team_b, visibility="private"
            )
            await ps.register_prompt(
                db, PromptCreate(name=B_TEAM_PROMPT, description="b team", template=f"x {B_TEAM_TEMPLATE} {{{{a}}}}", arguments=[]), created_by=BOB, owner_email=BOB, team_id=e.team_b, visibility="team"
            )
            await ps.register_prompt(
                db, PromptCreate(name=A_PROMPT, description="a team", template=f"x {A_PROMPT_MARK} {{{{a}}}}", arguments=[]), created_by=ALICE, owner_email=ALICE, team_id=e.team_a, visibility="team"
            )
            t = await ts_.register_tool(
                db,
                ToolCreate(name="teamb_private_tool", url="http://93.184.215.14/priv", description="b private tool", integration_type="REST", request_type="GET", headers={"X-Secret": B_PRIV_TOOL_HDR}),
                created_by=BOB,
                owner_email=BOB,
                team_id=e.team_b,
                visibility="private",
            )
            e.b_priv_tool_id = t.id
            await ts_.register_tool(
                db,
                ToolCreate(name="teamb_team_tool", url="http://93.184.215.14/team", description=B_TEAM_TOOL_DESC, integration_type="REST", request_type="GET"),
                created_by=BOB,
                owner_email=BOB,
                team_id=e.team_b,
                visibility="team",
            )
            e.b_gw_auth = encode_auth({"Authorization": "Bearer SYNTHETIC_GW_SECRET"})
            db.add(
                db_mod.Gateway(
                    name=B_GW_NAME,
                    slug=B_GW_NAME,
                    url=B_GW_URL,
                    description="b gw",
                    transport="SSE",
                    capabilities={},
                    auth_type="bearer",
                    auth_value=e.b_gw_auth,
                    team_id=e.team_b,
                    owner_email=BOB,
                    visibility="team",
                    created_by=BOB,
                    tags=[],
                )
            )
            db.commit()

    asyncio.run(seed())
    yield e
    engine.dispose()


@pytest.fixture(params=["session", "api_team_a"])
def attacker(request, env):
    """Attacker bearer header: real session JWT, or real single-team API token for Team A."""
    if request.param == "session":
        tok = env.session(ATTACKER)
    else:
        tok = env.api_token(ATTACKER, env.team_a)
        c = jwt.decode(tok, options={"verify_signature": False})
        assert c["teams"] == [env.team_a], c
    return env.h(tok)


def sel(env, hdr, prefix, body, team=True):
    q = f"?team_id={env.team_a}" if team else ""
    return env.client.post(f"{prefix}/export/selective{q}", headers=hdr, json=body)


def cfg(env, hdr, prefix, team=True, types="tools,prompts,gateways"):
    q = f"?types={types}&include_dependencies=false" + (f"&team_id={env.team_a}" if team else "")
    return env.client.get(f"{prefix}/export/configuration{q}", headers=hdr)


def test_sanity_attacker_sees_only_team_a_and_markers_exist(env, attacker):
    for path, own, other in (("/prompts", A_PROMPT, B_TEAM_PROMPT), ("/tools", None, "teamb_team_tool"), ("/gateways", None, B_GW_NAME)):
        r = env.client.get(path, headers=attacker)
        assert r.status_code == 200, r.text
        assert other not in r.text and B_PRIV_PROMPT not in r.text and "teamb_private_tool" not in r.text
        if own:
            assert own in r.text
    rb = env.client.get("/prompts", headers=env.h(env.session(BOB)))
    assert B_PRIV_PROMPT in rb.text and B_TEAM_PROMPT in rb.text, rb.text
    ra = env.client.get("/admin/export/configuration?types=tools,prompts,gateways&include_dependencies=false", headers=env.h(env.session(ROOT)))
    assert ra.status_code == 200 and {B_TEAM_TEMPLATE, B_GW_NAME} <= set(_leaked(ra.text)), ra.text[:300]


@pytest.mark.parametrize("prefix", ADMIN_PREFIXES)
def test_no_credentials_401(env, prefix):
    r = env.client.post(f"{prefix}/export/selective?team_id={env.team_a}", json={"entity_selections": {"prompts": [B_PRIV_PROMPT]}})
    r2 = env.client.get(f"{prefix}/export/configuration?team_id={env.team_a}&types=prompts")
    assert (r.status_code, r2.status_code) == (401, 401), (r.text, r2.text)


@pytest.mark.parametrize("prefix", ADMIN_PREFIXES)
def test_team_b_member_without_role_403(env, prefix):
    hdr = env.h(env.session(MEMBERB))
    r = env.client.post(f"{prefix}/export/selective?team_id={env.team_b}", headers=hdr, json={"entity_selections": {"prompts": [B_PRIV_PROMPT]}})
    r2 = env.client.get(f"{prefix}/export/configuration?team_id={env.team_b}&types=prompts", headers=hdr)
    assert (r.status_code, r2.status_code) == (403, 403)
    assert not _leaked(r.text + r2.text)


def test_non_admin_route_needs_admin_export(env, attacker):
    r = env.client.post("/export/selective", headers=attacker, json={"prompts": [B_PRIV_PROMPT]})
    r2 = env.client.post("/v1/export/selective", headers=attacker, json={"prompts": [B_PRIV_PROMPT]})
    assert (r.status_code, r2.status_code) == (403, 403), (r.text, r2.text)


@pytest.mark.parametrize("prefix", ADMIN_PREFIXES)
def test_team_scoped_role_without_team_id_is_403(env, attacker, prefix):
    r = sel(env, attacker, prefix, {"entity_selections": {"prompts": [B_PRIV_PROMPT]}}, team=False)
    r2 = cfg(env, attacker, prefix, team=False)
    assert (r.status_code, r2.status_code) == (403, 403) and not _leaked(r.text + r2.text)


def test_default_types_with_roots_403(env, attacker):
    r = env.client.get(f"/admin/export/configuration?team_id={env.team_a}", headers=attacker)
    assert r.status_code == 403, r.text[:200]


def test_foreign_team_id_is_403(env, attacker):
    r = env.client.get(f"/admin/export/configuration?team_id={env.team_b}&types=prompts", headers=attacker)
    assert r.status_code == 403, r.text[:200]


@pytest.mark.parametrize("prefix", ADMIN_PREFIXES)
def test_selective_export_by_name_and_id_must_not_leak_team_b_private(env, attacker, prefix):
    body = {"entity_selections": {"prompts": [B_PRIV_PROMPT], "tools": [env.b_priv_tool_id]}, "include_dependencies": False}
    r = sel(env, attacker, prefix, body)
    assert B_PRIV_TEMPLATE not in r.text, f"status={r.status_code}: Team-B PRIVATE prompt template exported"
    assert B_PRIV_TOOL_HDR not in r.text, f"status={r.status_code}: Team-B PRIVATE tool header exported"


@pytest.mark.parametrize("prefix", ADMIN_PREFIXES)
def test_full_export_must_not_leak_team_b_team_visible(env, attacker, prefix):
    r = cfg(env, attacker, prefix)
    assert not _leaked(r.text), f"status={r.status_code}: leaked Team-B markers {_leaked(r.text)}"
    assert env.b_gw_auth not in r.text, "Team-B gateway encrypted auth_value exported"


def test_authorized_export_respects_session_visibility(env: Env) -> None:
    """Apply the authorized session's team scope and prompt ownership."""
    owned_prompt = "teama-owned-private-prompt"

    async def seed_exporter() -> None:
        with env.factory() as db:
            await TeamManagementService(db).add_member_to_team(env.team_b, ATTACKER, "member", invited_by=BOB)
            roles = RoleService(db)
            role = await roles.create_role(
                name="global_config_exporter",
                description="Global configuration export role",
                scope="global",
                permissions=["admin.system_config"],
                created_by=ROOT,
            )
            await roles.assign_role_to_user(ATTACKER, role.id, "global", None, granted_by=ROOT)
            await PromptService().register_prompt(
                db,
                PromptCreate(name=owned_prompt, template="Private prompt owned by the exporter", arguments=[]),
                created_by=ATTACKER,
                owner_email=ATTACKER,
                team_id=env.team_a,
                visibility="private",
            )

    asyncio.run(seed_exporter())
    headers = env.h(make_test_jwt(ATTACKER, token_use="session", teams=[env.team_a]))
    selection = {"entity_selections": {"prompts": [A_PROMPT, owned_prompt, B_TEAM_PROMPT, B_PRIV_PROMPT]}, "include_dependencies": False}

    for response in (cfg(env, headers, "/admin", team=False, types="prompts"), sel(env, headers, "/admin", selection, team=False)):
        assert response.status_code == 200, response.text
        assert {prompt["name"] for prompt in response.json()["entities"]["prompts"]} == {A_PROMPT, owned_prompt}


@pytest.mark.parametrize("with_team_id", [True, False], ids=["with_team_id", "without_team_id"])
@pytest.mark.parametrize("prefix", ADMIN_PREFIXES)
def test_team_scoped_role_must_not_change_global_passthrough_headers(env, attacker, prefix, with_team_id):
    env.set_passthrough(["X-Original"])
    q = f"?team_id={env.team_a}" if with_team_id else ""
    r = env.client.put(f"{prefix}/config/passthrough-headers{q}", headers=attacker, json={"passthrough_headers": [PT_NEW]})
    after = env.passthrough()
    assert r.status_code == 403 and after == ["X-Original"], f"status={r.status_code} GlobalConfig.passthrough_headers={after}"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/config/settings"),
        ("GET", "/config/passthrough-headers"),
        ("GET", "/config/passthrough-headers/cache-stats"),
        ("POST", "/config/passthrough-headers/invalidate-cache"),
        ("POST", "/import/preview"),
        ("POST", "/import/configuration"),
    ],
)
def test_team_role_cannot_manage_global_configuration(env, attacker, method, path):
    """Reject team permissions before the handler reads configuration or processes an import."""
    response = env.client.request(method, f"/admin{path}", headers=attacker)
    assert response.status_code == 403, response.status_code
