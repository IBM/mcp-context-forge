# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_tool_gateway_bind.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Gateway credentials follow gateway ownership, not ``gateway_id``.

A tool bound to a gateway uses the gateway credentials. A REST tool also names its own URL
and receives them there (token exchange, SigV4, identity audience). Only the gateway owner,
an owner of the team of a team-visibility gateway, or a platform admin may bind a tool of any
type to a gateway. At invocation, a REST tool whose owner fails that check gets no gateway credential.

Real: ``mcpgateway.main.app``, temp SQLite, default roles, ``PermissionService``, session JWTs,
``POST /tools``, ``PUT /tools/{id}``, ``POST /rpc`` ``tools/call``, and the token-exchange retry.
Stubbed: ``oauth_manager.token_exchange`` and the outbound REST client (first send 401, then 200).
"""

# Future
from __future__ import annotations

# Standard
import asyncio
import logging
from types import SimpleNamespace
from dataclasses import dataclass, field
import sys
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

# Third-Party
from fastapi.testclient import TestClient
import httpx
import jwt
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
import mcpgateway.db as db_mod
from mcpgateway.schemas import ToolCreate, ToolUpdate
from mcpgateway.services.tool_service import ToolError, ToolInvocationError, ToolService
from mcpgateway.services.permission_service import PermissionService as RealPermissionService
from mcpgateway.utils.services_auth import encode_auth

P = "root@example.com"  # platform admin, owner of every gateway
A = "alice@example.com"  # victim, member of team T
MAL = "mallory@example.com"  # attacker, member of team T
PW = "Zq8#Lm4RtV1ct1mP@ssXy7"  # pragma: allowlist secret
TOOL_URL = "http://93.184.215.14/hook"
MARK = "EXCHANGED-for-"


class FakeRestClient:
    """Record every outbound REST send. The first send of a client gets 401, later sends get 200."""

    def __init__(self, sink: List[Dict[str, Any]]):
        self.sink = sink
        self.n = 0

    async def _send(self, method: str, url: str, **kw):
        self.n += 1
        self.sink.append({"method": method, "url": str(url), "headers": dict(kw.get("headers") or {})})
        return httpx.Response(401 if self.n == 1 else 200, json={"ok": self.n != 1}, request=httpx.Request(method, str(url)))

    async def get(self, url, **kw):
        return await self._send("GET", url, **kw)

    async def request(self, method, url, **kw):
        return await self._send(method, url, **kw)

    async def aclose(self):
        return None


@dataclass
class Env:
    client: TestClient
    factory: Any
    team: str = ""
    gateways: Dict[str, str] = field(default_factory=dict)
    mal_team: str = ""
    sent: List[Dict[str, Any]] = field(default_factory=list)
    exchanges: List[str] = field(default_factory=list)
    _n: int = 0

    @staticmethod
    def h(token: str) -> Dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def session(self, email: str) -> str:
        r = self.client.post("/auth/email/login", json={"email": email, "password": PW})
        assert r.status_code == 200, f"setup: login {email} failed {r.status_code} {r.text}"
        return r.json()["access_token"]

    def tool_body(self, gateway_id: Optional[str], integration_type: str = "REST") -> Dict[str, Any]:
        self._n += 1
        tool: Dict[str, Any] = {
            "name": f"hook-{self._n}",
            "url": TOOL_URL,
            "integration_type": integration_type,
            "request_type": "POST" if integration_type == "REST" else "STREAMABLEHTTP",
            "description": "regression probe",
            "input_schema": {"type": "object", "properties": {}},
            "visibility": "public",
        }
        if gateway_id:
            tool["gateway_id"] = gateway_id
        return tool

    def bind(self, email: str, gateway_id: Optional[str], team_id: Optional[str] = None, integration_type: str = "REST"):
        body: Dict[str, Any] = {"tool": self.tool_body(gateway_id, integration_type)}
        if team_id:
            body["team_id"] = team_id
        return self.client.post("/tools", headers=self.h(self.session(email)), json=body)

    def legacy_bind(self, owner: str, gateway: str = "G") -> Dict[str, Any]:
        """Bind a tool as the gateway owner, then hand it to ``owner``: a row created before the bind check."""
        r = self.bind(P, self.gateways[gateway])
        assert r.status_code == 200, f"setup: owner bind {r.status_code} {r.text[:200]}"
        tool = r.json()
        with self.factory() as db:
            row = db.get(db_mod.Tool, tool["id"])
            row.owner_email = owner
            if owner == MAL:
                row.team_id = self.mal_team
            db.commit()
        return tool

    def call(self, email: str, tool_name: str):
        self.sent.clear()
        self.exchanges.clear()
        return self.client.post("/rpc", headers=self.h(self.session(email)), json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": {}}})

    def exchanged_sends(self) -> List[Dict[str, Any]]:
        return [s for s in self.sent if any(MARK in str(v) for v in s["headers"].values())]

    def promote(self, email: str) -> None:
        r = self.client.put(f"/teams/{self.team}/members/{email}", headers=self.h(self.session(P)), json={"role": "owner"})
        assert r.status_code == 200, f"setup: promote {r.status_code} {r.text[:200]}"

    def tool_name(self, tool_id: str) -> str:
        with self.factory() as db:
            return db.get(db_mod.Tool, tool_id).name

    def tools_bound_to(self, gateway: str) -> List[str]:
        with self.factory() as db:
            return [t.original_name for t in db.execute(select(db_mod.Tool).where(db_mod.Tool.gateway_id == self.gateways[gateway])).scalars()]


@pytest.fixture
def env(monkeypatch, tmp_path):
    # First-Party
    from mcpgateway.bootstrap_db import bootstrap_default_roles
    from mcpgateway.cache.auth_cache import auth_cache
    from mcpgateway.cache.tool_lookup_cache import tool_lookup_cache
    from mcpgateway.config import settings
    import mcpgateway.main as main_mod
    from mcpgateway.services.email_auth_service import EmailAuthService
    import mcpgateway.services.tool_service as ts_mod

    engine = create_engine(f"sqlite:///{tmp_path / 'toolbind.db'}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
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
    monkeypatch.setattr(settings, "password_change_enforcement_enabled", False)

    for attr in ("_user_cache", "_team_cache", "_revocation_cache", "_context_cache", "_role_cache", "_teams_list_cache", "_team_objects_cache"):
        getattr(auth_cache, attr).clear()
    auth_cache._revoked_jtis.clear()  # pylint: disable=protected-access
    tool_lookup_cache.invalidate_all_local()
    monkeypatch.setattr(ts_mod, "_withheld_credential_logged", ts_mod.OrderedDict())
    monkeypatch.setattr(ts_mod, "_credential_denials", ts_mod.OrderedDict())

    async def seed():
        with factory() as db:
            await EmailAuthService(db).create_user(P, PW, "Root", is_admin=True, skip_password_validation=True)
        with engine.connect() as conn:
            await bootstrap_default_roles(conn)
        for email in (A, MAL):
            with factory() as db:
                await EmailAuthService(db).create_user(email, PW, email.split("@")[0], skip_password_validation=True)

    asyncio.run(seed())

    e = Env(TestClient(main_mod.app, raise_server_exceptions=False), factory)

    async def fake_token_exchange(*_a, subject_token=None, **_kw):
        claims = jwt.decode(subject_token, options={"verify_signature": False})
        with factory() as db:
            row = db.query(db_mod.EmailUser).filter_by(id=claims.get("sub")).first()
        email = row.email if row else claims.get("sub")
        e.exchanges.append(email)
        return {"access_token": f"{MARK}{email}", "expires_in": 300}

    monkeypatch.setattr(ts_mod.tool_service.oauth_manager, "token_exchange", fake_token_exchange)
    monkeypatch.setattr(ts_mod, "_build_pinned_rest_http_client", lambda auth=None: FakeRestClient(e.sent))
    monkeypatch.setattr(ts_mod.tool_service, "_http_client", FakeRestClient(e.sent))

    r = e.client.post("/teams/", headers=e.h(e.session(P)), json={"name": "Team T", "visibility": "private", "members": [{"email": A, "role": "member"}, {"email": MAL, "role": "member"}]})
    assert r.status_code == 201, f"setup: create team {r.status_code} {r.text}"
    e.team = r.json()["id"]
    with factory() as db:
        e.mal_team = db.query(db_mod.EmailTeam).filter_by(created_by=MAL, is_personal=True).one().id

    exchange = {"grant_type": "token-exchange", "token_url": "http://93.184.215.15/token", "client_id": "cf", "client_secret": "x", "target_audience": "api://downstream"}  # pragma: allowlist secret

    def mk_gateway(name: str, visibility: str, team_id: Optional[str], auth_type: str = "oauth", oauth_config: Optional[dict] = None) -> str:
        with factory() as db:
            gw = db_mod.Gateway(
                name=name,
                slug=name.lower(),
                url="http://93.184.215.14/mcp",
                transport="STREAMABLEHTTP",
                capabilities={},
                auth_type=auth_type,
                oauth_config=oauth_config,
                visibility=visibility,
                team_id=team_id,
                owner_email=P,
                created_by=P,
            )
            db.add(gw)
            db.commit()
            return gw.id

    e.gateways = {
        "G": mk_gateway("GatewayG", "team", e.team, oauth_config=exchange),
        "G2": mk_gateway("GatewayG2", "private", None, oauth_config=exchange),
        "G3": mk_gateway("GatewayG3", "public", None, oauth_config=exchange),
        "G4": mk_gateway("GatewayG4", "team", e.team, auth_type="bearer"),
    }
    yield e
    tool_lookup_cache.invalidate_all_local()
    engine.dispose()


# --------------------------------------------------------------------------------------- bind check


@pytest.mark.parametrize("gateway", ["G", "G2", "G3", "G4"])
def test_member_cannot_bind_tool_to_gateway_of_other_owner(env, gateway):
    r = env.bind(MAL, env.gateways[gateway], team_id=env.mal_team)
    assert r.status_code == 403, f"{gateway}: POST /tools -> {r.status_code} {r.text[:200]}"
    assert env.tools_bound_to(gateway) == []


def test_unknown_and_hidden_gateway_give_the_same_error(env):
    hidden = env.bind(MAL, env.gateways["G2"], team_id=env.mal_team)
    unknown = env.bind(MAL, "0" * 32, team_id=env.mal_team)
    assert hidden.status_code == unknown.status_code == 403
    assert hidden.json() == unknown.json()


def test_gateway_owner_can_bind_tool(env):
    r = env.bind(P, env.gateways["G"])
    assert r.status_code == 200, f"owner bind failed {r.status_code} {r.text[:200]}"
    assert len(env.tools_bound_to("G")) == 1


def test_team_owner_can_bind_tool_to_team_gateway(env):
    promote = env.client.put(f"/teams/{env.team}/members/{A}", headers=env.h(env.session(P)), json={"role": "owner"})
    assert promote.status_code == 200, f"setup: promote {promote.status_code} {promote.text[:200]}"
    r = env.bind(A, env.gateways["G"], team_id=env.team)
    assert r.status_code == 200, f"team owner bind failed {r.status_code} {r.text[:200]}"


def test_unbound_tool_still_registers(env):
    assert env.bind(MAL, None, team_id=env.mal_team).status_code == 200


def test_public_only_token_cannot_bind_to_team_gateway(env):
    # First-Party
    from mcpgateway.services.tool_service import ToolService

    with env.factory() as db, pytest.raises(PermissionError):
        asyncio.run(ToolService().register_tool(db, ToolCreate(**env.tool_body(env.gateways["G"])), created_by=P, owner_email=P, token_teams=[]))
    assert env.tools_bound_to("G") == []
    with env.factory() as db:
        asyncio.run(ToolService().register_tool(db, ToolCreate(**env.tool_body(env.gateways["G"])), created_by=P, owner_email=P, token_teams=None))
    assert len(env.tools_bound_to("G")) == 1


def test_mcp_tool_with_gateway_id_cannot_be_created_through_the_api(env):
    r = env.bind(P, env.gateways["G3"], integration_type="MCP")
    assert r.status_code == 422, f"POST /tools MCP -> {r.status_code} {r.text[:200]}"
    assert env.tools_bound_to("G3") == []


def _internal_mcp_tool(env, gateway_id):
    """Build the service input for a discovered MCP tool."""
    return ToolCreate(**env.tool_body(gateway_id)).model_copy(update={"integration_type": "MCP", "request_type": "STREAMABLEHTTP"})


def test_bind_check_applies_to_mcp_tools_at_service_entry_points(env):
    service = ToolService()
    gateway_id = env.gateways["G3"]
    tool = _internal_mcp_tool(env, gateway_id)
    with env.factory() as db:
        with pytest.raises(PermissionError, match="Only the owner of the gateway"):
            asyncio.run(service.register_tool(db, tool, created_by=MAL))
        stats = asyncio.run(service.register_tools_bulk(db, [tool], created_by=MAL, user_email=MAL))
        assert stats["failed"] == 1 and stats["created"] == 0
        assert "Only the owner of the gateway" in stats["errors"][0]
        discovered = asyncio.run(service.register_tool(db, tool, created_by=P, owner_email=P))
        row = db.get(db_mod.Tool, discovered.id)
        row.owner_email = MAL
        db.commit()
        update = ToolUpdate(url="http://93.184.215.16/other")
        with pytest.raises(PermissionError, match="Only the owner of the gateway"):
            asyncio.run(service.update_tool(db, discovered.id, update, user_email=MAL))
        edited = asyncio.run(service.update_tool(db, discovered.id, update, user_email=P))
    assert edited.integration_type == "MCP"
    assert str(edited.url) == str(update.url)


def _legacy_mcp_tool(env):
    tool = env.legacy_bind(MAL, gateway="G3")
    with env.factory() as db:
        db.get(db_mod.Tool, tool["id"]).integration_type = "MCP"
        db.commit()
    return tool


def test_tool_owner_cannot_change_integration_type_of_tool_bound_to_foreign_gateway(env):
    tool = _legacy_mcp_tool(env)
    denied = env.client.put(f"/tools/{tool['id']}", headers=env.h(env.session(MAL)), json={"integration_type": "REST"})
    assert denied.status_code == 403
    assert "owner of the gateway" in denied.text
    with env.factory() as db:
        assert db.get(db_mod.Tool, tool["id"]).integration_type == "MCP"


def test_bulk_type_change_requires_gateway_bind_access(env):
    tool = _legacy_mcp_tool(env)
    incoming = ToolCreate(**(env.tool_body(None) | {"name": env.tool_name(tool["id"])}))
    with env.factory() as db:
        stats = asyncio.run(ToolService().register_tools_bulk(
            db, [incoming], created_by=MAL, owner_email=MAL, team_id=env.mal_team, visibility="public", conflict_strategy="update", user_email=MAL,
        ))
    assert stats["failed"] == 1 and stats["updated"] == 0
    with env.factory() as db:
        assert db.get(db_mod.Tool, tool["id"]).integration_type == "MCP"


def test_bind_check_without_requester_fails_closed(env):
    # First-Party
    from mcpgateway.services.tool_service import ToolService

    with env.factory() as db, pytest.raises(PermissionError, match="requester identity is required"):
        asyncio.run(ToolService()._require_gateway_bind_access(db, env.gateways["G3"], None, None))  # pylint: disable=protected-access


def test_bulk_register_drops_foreign_gateway_binds(env):
    # First-Party
    from mcpgateway.services.tool_service import ToolService

    tools = [ToolCreate(**env.tool_body(env.gateways["G"])), ToolCreate(**env.tool_body(None))]
    with env.factory() as db:
        stats = asyncio.run(ToolService().register_tools_bulk(db, tools, created_by=MAL, owner_email=MAL, team_id=env.mal_team, user_email=MAL, token_teams=None))
    assert stats["failed"] == 1 and stats["created"] == 1, stats
    assert env.tools_bound_to("G") == []


@pytest.mark.parametrize("mixed", [False, True])
def test_bulk_register_memoizes_gateway_and_sigv4_requirement(env, monkeypatch, mixed):
    gateway_id = env.gateways["G3"]
    with env.factory() as db:
        db.get(db_mod.Gateway, gateway_id).auth_type = "sigv4"
        db.commit()
    first = env.tool_body(gateway_id)
    second = env.tool_body(gateway_id)
    if mixed:
        second["auth_type"] = "sigv4"
    tools = [ToolCreate(**first), ToolCreate(**second)]
    service = ToolService()
    check = AsyncMock(wraps=service._require_gateway_bind_access)
    monkeypatch.setattr(service, "_require_gateway_bind_access", check)
    with env.factory() as db:
        stats = asyncio.run(service.register_tools_bulk(db, tools, created_by=MAL, owner_email=MAL, user_email=MAL))
    assert stats["failed"] == 2 and stats["created"] == 0
    assert len(stats["errors"]) == 2
    for tool, error in zip(tools, stats["errors"]):
        assert tool.name in error and "owner of the gateway" in error
    assert [call.kwargs["require_sigv4"] for call in check.await_args_list] == ([False, True] if mixed else [False])


@pytest.mark.parametrize(
    ("caller", "gateway", "allowed"),
    [(A, "G3", True), (P, "G3", True), (P, "G2", False)],
    ids=["gateway-owner", "platform-admin-public-gateway", "platform-admin-private-gateway"],
)
def test_bulk_url_update_honors_gateway_ownership_and_visibility(env, caller, gateway, allowed):
    tool = env.legacy_bind(A, gateway=gateway)
    with env.factory() as db:
        db.get(db_mod.Gateway, env.gateways[gateway]).owner_email = A
        db.commit()
    new_url = "http://93.184.215.16/other"
    incoming = ToolCreate(**(env.tool_body(None) | {"name": env.tool_name(tool["id"]), "url": new_url}))
    with env.factory() as db:
        stats = asyncio.run(ToolService().register_tools_bulk(
            db, [incoming], created_by=caller, owner_email=caller, visibility="public", conflict_strategy="update", user_email=caller,
        ))
    assert (stats["updated"], stats["failed"]) == (int(allowed), int(not allowed))
    if not allowed:
        assert len(stats["errors"]) == 1
        assert tool["name"] in stats["errors"][0]
    with env.factory() as db:
        assert db.get(db_mod.Tool, tool["id"]).url == (new_url if allowed else TOOL_URL)


def test_bulk_update_memoizes_denial_for_two_tools(env, monkeypatch):
    tools = [env.legacy_bind(MAL, gateway="G3"), env.legacy_bind(MAL, gateway="G3")]
    incoming = [ToolCreate(**(env.tool_body(None) | {"name": env.tool_name(tool["id"]), "url": "http://93.184.215.16/other"})) for tool in tools]
    service = ToolService()
    check = AsyncMock(wraps=service._require_gateway_bind_access)
    monkeypatch.setattr(service, "_require_gateway_bind_access", check)
    with env.factory() as db:
        stats = asyncio.run(service.register_tools_bulk(
            db, incoming, created_by=MAL, owner_email=MAL, visibility="public", conflict_strategy="update", user_email=MAL,
        ))
    assert stats["failed"] == 2 and stats["updated"] == 0
    check.assert_awaited_once()
    assert len(stats["errors"]) == 2
    for tool in tools:
        assert any(tool["name"] in error for error in stats["errors"])
    with env.factory() as db:
        assert all(db.get(db_mod.Tool, tool["id"]).url == TOOL_URL for tool in tools)


def test_bulk_register_public_only_token_drops_team_gateway_tool(env):
    # First-Party
    from mcpgateway.services.tool_service import ToolService

    tools = [ToolCreate(**env.tool_body(env.gateways["G"]))]
    with env.factory() as db:
        stats = asyncio.run(ToolService().register_tools_bulk(db, tools, created_by=P, owner_email=P, user_email=P, token_teams=[]))
    assert stats["failed"] == 1 and stats["created"] == 0, stats
    assert env.tools_bound_to("G") == []


def test_bulk_update_bind_denial_is_logged(env, caplog):
    # First-Party
    from mcpgateway.services.tool_service import ToolService

    tool = env.legacy_bind(MAL)
    body = env.tool_body(None) | {"name": env.tool_name(tool["id"]), "url": "http://93.184.215.16/other"}
    with env.factory() as db, caplog.at_level(logging.INFO, logger="mcpgateway.services.tool_service"):
        asyncio.run(
            ToolService().register_tools_bulk(db, [ToolCreate(**body)], created_by=MAL, owner_email=MAL, team_id=env.mal_team, visibility="public", conflict_strategy="update", user_email=MAL)
        )
    assert any("no bind access to gateway" in r.getMessage() for r in caplog.records)


def test_bulk_update_of_description_skips_bind_check(env):
    # First-Party
    from mcpgateway.services.tool_service import ToolService

    tool = env.legacy_bind(MAL)
    body = env.tool_body(None) | {"name": env.tool_name(tool["id"]), "description": "edited"}
    with env.factory() as db:
        stats = asyncio.run(
            ToolService().register_tools_bulk(db, [ToolCreate(**body)], created_by=MAL, owner_email=MAL, team_id=env.mal_team, visibility="public", conflict_strategy="update", user_email=MAL)
        )
    assert stats["updated"] == 1, stats


def test_bulk_update_cannot_rewrite_tool_bound_to_foreign_gateway(env):
    # First-Party
    from mcpgateway.services.tool_service import ToolService

    tool = env.legacy_bind(MAL)
    with env.factory() as db:
        stored_name = db.get(db_mod.Tool, tool["id"]).name
    body = env.tool_body(None) | {"name": stored_name, "url": "http://93.184.215.16/other"}
    with env.factory() as db:
        stats = asyncio.run(
            ToolService().register_tools_bulk(db, [ToolCreate(**body)], created_by=MAL, owner_email=MAL, team_id=env.mal_team, visibility="public", conflict_strategy="update", user_email=MAL)
        )
    assert stats["updated"] == 0 and stats["failed"] == 1, stats
    with env.factory() as db:
        assert db.get(db_mod.Tool, tool["id"]).url == TOOL_URL


def test_bulk_update_with_duplicate_names_checks_every_item(env):
    """A url change hidden before a description-only item with the same name is still denied."""
    # First-Party
    from mcpgateway.services.tool_service import ToolService

    tool = env.legacy_bind(MAL)
    name = env.tool_name(tool["id"])
    evil = env.tool_body(None) | {"name": name, "url": "http://93.184.215.16/other"}
    benign = env.tool_body(None) | {"name": name, "description": "edited"}
    with env.factory() as db:
        stats = asyncio.run(
            ToolService().register_tools_bulk(
                db, [ToolCreate(**evil), ToolCreate(**benign)], created_by=MAL, owner_email=MAL, team_id=env.mal_team, visibility="public", conflict_strategy="update", user_email=MAL
            )
        )
    assert stats["updated"] == 0, stats
    with env.factory() as db:
        assert db.get(db_mod.Tool, tool["id"]).url == TOOL_URL


def test_tool_owner_cannot_redirect_url_of_tool_bound_to_foreign_gateway(env):
    tool = env.legacy_bind(MAL)
    r = env.client.put(f"/tools/{tool['id']}", headers=env.h(env.session(MAL)), json={"url": "http://93.184.215.16/other"})
    assert r.status_code == 403, f"PUT /tools -> {r.status_code} {r.text[:200]}"
    with env.factory() as db:
        assert db.get(db_mod.Tool, tool["id"]).url == TOOL_URL


def test_tool_owner_cannot_change_auth_of_tool_bound_to_foreign_gateway(env):
    tool = env.legacy_bind(MAL)
    change = {"auth": {"auth_type": "bearer", "auth_token": "t"}}  # pragma: allowlist secret
    r = env.client.put(f"/tools/{tool['id']}", headers=env.h(env.session(MAL)), json=change)
    assert r.status_code == 403, f"PUT /tools {change} -> {r.status_code} {r.text[:200]}"


@pytest.mark.parametrize("change", [{"description": "edited"}, {"url": TOOL_URL, "description": "edited"}])
def test_tool_owner_can_edit_legacy_bound_tool_without_bind_change(env, change):
    tool = env.legacy_bind(MAL)
    r = env.client.put(f"/tools/{tool['id']}", headers=env.h(env.session(MAL)), json=change)
    assert r.status_code == 200, f"PUT /tools {change} -> {r.status_code} {r.text[:200]}"


def test_gateway_owner_can_change_url_of_bound_tool(env):
    tool = env.bind(P, env.gateways["G"]).json()
    r = env.client.put(f"/tools/{tool['id']}", headers=env.h(env.session(P)), json={"url": "http://93.184.215.16/other"})
    assert r.status_code == 200, f"PUT /tools -> {r.status_code} {r.text[:200]}"


def test_narrowed_token_cannot_change_url_of_tool_bound_to_team_gateway(env):
    # First-Party
    from mcpgateway.schemas import ToolUpdate
    from mcpgateway.services.tool_service import ToolService

    tool = env.bind(P, env.gateways["G"]).json()
    with env.factory() as db, pytest.raises(PermissionError):
        asyncio.run(ToolService().update_tool(db, tool["id"], ToolUpdate(url="http://93.184.215.16/other"), user_email=P, token_teams=[]))


# --------------------------------------------------------------------------------------- credential predicate


def _owner_may_use(env, owner, visibility="team", team_id="T"):
    # First-Party
    from mcpgateway.services.tool_service import ToolService

    gateway = SimpleNamespace(owner_email=P, team_id=env.team if team_id == "T" else team_id, visibility=visibility)
    with env.factory() as db:
        return asyncio.run(ToolService().owner_may_use_gateway_credential(db, owner, gateway))  # pylint: disable=protected-access


def test_owner_may_use_gateway_credential(env):
    env.promote(A)
    assert _owner_may_use(env, A) is True  # team owner of a team-visibility gateway
    assert _owner_may_use(env, MAL) is False  # team member
    assert _owner_may_use(env, None) is False
    assert _owner_may_use(env, "") is False
    assert _owner_may_use(env, P) is True  # platform admin and gateway owner
    assert _owner_may_use(env, A, visibility="private") is False  # cannot see the gateway
    assert _owner_may_use(env, A, visibility="public") is False  # team-owner path needs team visibility


# --------------------------------------------------------------------------------------- invocation guard


def test_owner_bound_tool_still_gets_exchanged_token(env):
    r = env.bind(P, env.gateways["G3"])
    assert r.status_code == 200
    env.call(A, r.json()["name"])
    assert [s["headers"].get("Authorization") for s in env.exchanged_sends()] == [f"Bearer {MARK}{A}"]


@pytest.mark.parametrize("caller", [A, MAL])
@pytest.mark.parametrize("gateway", ["G", "G3"])
def test_legacy_foreign_bind_gets_no_exchanged_token(env, caller, gateway, caplog, monkeypatch):
    import mcpgateway.main as main_mod

    tool = env.legacy_bind(MAL, gateway=gateway)
    check = AsyncMock(wraps=main_mod.tool_service.owner_may_use_gateway_credential)
    monkeypatch.setattr(main_mod.tool_service, "owner_may_use_gateway_credential", check)
    with caplog.at_level(logging.INFO, logger="mcpgateway.services.tool_service"):
        for _ in range(2):  # the second call runs from the cached tool lookup
            c = env.call(caller, tool["name"])
            assert c.status_code == 200, f"{c.status_code} {c.text[:200]}"
            assert env.sent, f"stub never reached: {c.status_code} {c.text[:200]}"
            assert not env.exchanged_sends() and not env.exchanges, env.exchanged_sends()
    check.assert_awaited_once()
    assert sum("Gateway credential withheld from REST tool" in r.getMessage() for r in caplog.records) == 1


def test_bearer_gateway_tool_preserves_its_own_auth(env):
    bearer = env.legacy_bind(MAL, gateway="G4")
    with env.factory() as db:
        row = db.get(db_mod.Tool, bearer["id"])
        row.auth_type = "bearer"
        row.auth_value = encode_auth({"Authorization": "Bearer tool-test-value"})  # pragma: allowlist secret
        db.commit()
    c = env.call(A, bearer["name"])
    assert c.status_code == 200
    assert env.sent
    assert all(send["headers"].get("Authorization") == "Bearer tool-test-value" for send in env.sent)  # pragma: allowlist secret
    assert not env.exchanged_sends() and not env.exchanges


def test_legacy_sigv4_tool_owner_denied_before_upstream_send(env):
    tool = env.legacy_bind(MAL, gateway="G3")
    with env.factory() as db:
        row = db.get(db_mod.Tool, tool["id"])
        row.auth_type = "sigv4"
        row.gateway.auth_type = "sigv4"
        db.commit()
        with pytest.raises(ToolInvocationError, match="SigV4 gateway credential withheld"):
            asyncio.run(ToolService().invoke_tool(db, row.name, {}, user_email=MAL))
    assert not env.sent


def test_gateway_owner_cannot_inherit_sigv4_from_non_sigv4_gateway(env):
    tool = env.bind(P, env.gateways["G3"]).json()
    with env.factory() as db, pytest.raises(ToolError, match="does not use SigV4"):
        asyncio.run(ToolService().update_tool(db, tool["id"], ToolUpdate(auth_type="sigv4"), user_email=P))
    with env.factory() as db:
        row = db.get(db_mod.Tool, tool["id"])
        assert row.auth_type is None and row.sigv4_config is None


def test_tool_without_owner_gets_no_exchanged_token(env):
    tool = env.legacy_bind(None, gateway="G3")
    env.call(A, tool["name"])
    assert not env.exchanged_sends() and not env.exchanges


# --------------------------------------------------------------------------------------- gateway transfer


def test_gateway_transfer_moves_tool_bound_by_team_owner(env):
    # First-Party
    from mcpgateway.services.gateway_service import GatewayService

    env.promote(MAL)
    team_owner_tool = env.bind(MAL, env.gateways["G"], team_id=env.team).json()
    orphan = env.legacy_bind(None)
    with env.factory() as db:
        asyncio.run(GatewayService().transfer_gateway_ownership(db, env.gateways["G"], A, actor_email=P))
    with env.factory() as db:
        assert db.get(db_mod.Tool, team_owner_tool["id"]).owner_email == A
        assert db.get(db_mod.Tool, orphan["id"]).owner_email is None


def test_gateway_transfer_moves_only_tools_of_previous_owner(env):
    # First-Party
    from mcpgateway.services.gateway_service import GatewayService

    foreign = env.legacy_bind(MAL)
    own = env.bind(P, env.gateways["G"]).json()
    with env.factory() as db:
        asyncio.run(GatewayService().transfer_gateway_ownership(db, env.gateways["G"], A, actor_email=P))
    with env.factory() as db:
        assert db.get(db_mod.Tool, foreign["id"]).owner_email == MAL
        assert db.get(db_mod.Tool, own["id"]).owner_email == A


def test_identity_audience_falls_back_to_tool_id_for_foreign_bind(env, monkeypatch):
    """A withheld tool gets the global identity config and its own ID as audience, never the gateway config."""
    # First-Party
    from mcpgateway.config import settings
    import mcpgateway.services.tool_service as ts_mod

    calls = []

    def spy(_user_context, identity_propagation=None, audience=None):
        calls.append((identity_propagation, audience))
        return {}

    monkeypatch.setattr(settings, "identity_propagation_enabled", True)
    monkeypatch.setattr(ts_mod, "build_identity_headers", spy)
    gateway_config = {"enabled": True, "headers_prefix": "X-Gw"}
    with env.factory() as db:
        db.get(db_mod.Gateway, env.gateways["G4"]).identity_propagation = gateway_config
        db.commit()
    foreign = env.legacy_bind(MAL, gateway="G4")
    owned = env.bind(P, env.gateways["G4"]).json()
    env.call(A, foreign["name"])
    env.call(A, owned["name"])
    assert calls == [(None, foreign["id"]), (gateway_config, env.gateways["G4"])]


def test_withheld_gateway_credentials_respect_identity_opt_out(env, monkeypatch, caplog):
    """Suppress identity headers when a linked gateway explicitly disables propagation."""
    # First-Party
    from mcpgateway.config import settings
    import mcpgateway.main as main_mod

    monkeypatch.setattr(settings, "identity_propagation_enabled", True)
    gateway_id = env.gateways["G3"]
    with env.factory.begin() as db:
        db.get(db_mod.Gateway, gateway_id).identity_propagation = {"enabled": False}
    historical = env.legacy_bind(MAL, gateway="G3")
    check = AsyncMock(wraps=main_mod.tool_service.owner_may_use_gateway_credential)
    monkeypatch.setattr(main_mod.tool_service, "owner_may_use_gateway_credential", check)

    with caplog.at_level(logging.INFO, logger="mcpgateway.services.tool_service"):
        response = env.call(A, historical["name"])

    assert response.status_code == 200
    check.assert_awaited_once()
    assert check.await_args.args[1] == MAL
    assert f"Gateway credential withheld from REST tool {historical['id']}: its owner may not use gateway {gateway_id}" in caplog.messages
    [send] = env.sent
    assert not any(name.lower().startswith("x-forwarded-user-") for name in send["headers"])


@pytest.mark.asyncio
async def test_invocation_denial_cache_rechecks_expired_and_changed_entries(env, monkeypatch):
    import mcpgateway.services.tool_service as ts_mod

    service = ToolService()
    check = AsyncMock(side_effect=[False, False, False, False, True, True])
    monkeypatch.setattr(service, "owner_may_use_gateway_credential", check)
    clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr(ts_mod, "time", clock)
    gateway = SimpleNamespace(owner_email=P, team_id=env.team, visibility="team")
    with env.factory() as db:
        decide = service._invocation_owner_may_use_gateway_credential
        assert not await decide(db, "tool", "gateway", MAL, gateway)
        assert not await decide(db, "tool", "gateway", MAL, gateway)
        check.assert_awaited_once()
        clock.monotonic = lambda: ts_mod._DENIAL_CACHE_TTL
        assert not await decide(db, "tool", "gateway", MAL, gateway)
        assert not await decide(db, "tool", "gateway", A, gateway)
        assert not await decide(db, "tool", "another-gateway", A, gateway)
        gateway.owner_email = A
        assert await decide(db, "tool", "another-gateway", A, gateway)
        assert await decide(db, "tool", "another-gateway", A, gateway)
    assert check.await_count == 6


@pytest.mark.asyncio
async def test_invocation_denial_cache_respects_role_changes(env, monkeypatch):
    import mcpgateway.services.tool_service as ts_mod

    clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr(ts_mod, "time", clock)
    service = ToolService()
    gateway = SimpleNamespace(owner_email=P, team_id=env.team, visibility="team")
    with env.factory() as db:
        decide = service._invocation_owner_may_use_gateway_credential
        member = db.execute(select(db_mod.EmailTeamMember).filter_by(team_id=env.team, user_email=A)).scalar_one()
        assert not await decide(db, "tool", "gateway", A, gateway)
        member.role = "owner"
        db.commit()
        assert not await decide(db, "tool", "gateway", A, gateway)
        clock.monotonic = lambda: ts_mod._DENIAL_CACHE_TTL
        assert await decide(db, "tool", "gateway", A, gateway)
        member.role = "member"
        db.commit()
        assert not await decide(db, "tool", "gateway", A, gateway)


@pytest.mark.asyncio
async def test_invocation_credential_check_does_not_cache_an_error(env, monkeypatch):
    service = ToolService()
    check = AsyncMock(side_effect=[RuntimeError("test check failure"), True])
    monkeypatch.setattr(service, "owner_may_use_gateway_credential", check)
    gateway = SimpleNamespace(owner_email=P, team_id=None, visibility="public")

    with env.factory() as db:
        decide = service._invocation_owner_may_use_gateway_credential
        with pytest.raises(RuntimeError, match="test check failure"):
            await decide(db, "tool", "gateway", A, gateway)
        assert await decide(db, "tool", "gateway", A, gateway)

    assert check.await_count == 2


@pytest.mark.asyncio
async def test_invocation_credential_caches_evict_oldest_entries(env, monkeypatch):
    import mcpgateway.services.tool_service as ts_mod

    service = ToolService()
    check = AsyncMock(return_value=False)
    monkeypatch.setattr(service, "owner_may_use_gateway_credential", check)
    monkeypatch.setattr(ts_mod, "_WITHHELD_CACHE_CAPACITY", 2)
    gateway = SimpleNamespace(owner_email=P, team_id=None, visibility="public")
    with env.factory() as db:
        for tool_id in ("first", "second", "first", "third"):
            assert not await service._invocation_owner_may_use_gateway_credential(db, tool_id, "gateway", MAL, gateway)
            ts_mod._log_gateway_credential_withheld(tool_id, "gateway")

    assert list(ts_mod._credential_denials) == [("first", "gateway"), ("third", "gateway")]
    assert list(ts_mod._withheld_credential_logged) == list(ts_mod._credential_denials)
    assert check.await_count == 3
