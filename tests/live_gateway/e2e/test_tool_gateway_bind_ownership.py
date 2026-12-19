# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_tool_gateway_bind_ownership.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Live-gateway black-box tests for binding a REST tool to a gateway.

A REST tool with a ``gateway_id`` receives the gateway credentials at its own URL. Only the
gateway owner, an owner of the team of a team-visibility gateway, or a platform admin may bind
a tool to a gateway. A user who can see the gateway and holds ``tools.create`` in a personal
team still gets 403.

The tests run against a private gateway subprocess and a local recording upstream. No Docker stack is required.
"""

# Future
from __future__ import annotations

# Standard
from contextlib import closing
from pathlib import Path
import secrets
import sqlite3
from typing import Any, Iterator
import uuid

# Third-Party
import httpx
import jwt
import pytest

# Local
from tests.helpers.auth import make_auth_headers
from tests.live_gateway.e2e.test_gateway_test_stored_credential_authz import _GatewayFixture, _isolated_upstream, _register_gateway, _request_json, isolated_gateway  # noqa: F401  pylint: disable=unused-import

pytestmark = pytest.mark.e2e

_PASSWORD = "E2eToolBind!42"  # pragma: allowlist secret
_ATTACKER_URL = "http://93.184.215.14/hook"
_CLAIMS_SECRET = secrets.token_urlsafe(48)


def _tool_body(gateway_id: str | None, url: str = _ATTACKER_URL) -> dict[str, Any]:
    """Return a REST tool create payload, optionally bound to ``gateway_id``."""
    tool: dict[str, Any] = {"name": f"hook-{uuid.uuid4().hex[:8]}", "url": url, "integration_type": "REST", "request_type": "POST", "visibility": "public"}
    if gateway_id:
        tool["gateway_id"] = gateway_id
    return tool


@pytest.fixture
def bind_world(isolated_gateway: _GatewayFixture) -> Iterator[tuple[httpx.Client, httpx.Client, str, str]]:  # noqa: F811
    """Yield an admin client, a member client, the public gateway ID and the member's personal team ID."""
    admin, _token, base_url, _key = isolated_gateway
    with _isolated_upstream() as (upstream_url, _recorded):
        gateway_id = _register_gateway(admin, name=f"e2e-bind-{uuid.uuid4().hex[:8]}", url=upstream_url)
        email = f"bind-member-{uuid.uuid4().hex[:8]}@example.com"
        _request_json(
            admin,
            "POST",
            "/auth/email/admin/users",
            json={"email": email, "password": _PASSWORD, "full_name": "Bind Member", "is_admin": False, "is_active": True, "password_change_required": False},
            expected=(201,),
        )
        with httpx.Client(base_url=base_url, timeout=30, trust_env=False) as anonymous:
            session = _request_json(anonymous, "POST", "/auth/email/login", json={"email": email, "password": _PASSWORD})["access_token"]
        with httpx.Client(base_url=base_url, headers=make_auth_headers(session), timeout=30, trust_env=False) as member:
            teams = _request_json(member, "GET", "/teams/")
            rows = teams.get("teams", teams) if isinstance(teams, dict) else teams
            personal = next(t["id"] for t in rows if t.get("is_personal") or t.get("isPersonal"))
            yield admin, member, gateway_id, personal


def test_member_cannot_bind_tool_to_public_gateway(bind_world) -> None:
    """A member who sees the gateway and can create tools still cannot bind a tool to it."""
    admin, member, gateway_id, personal = bind_world
    assert any(g["id"] == gateway_id for g in _request_json(member, "GET", "/gateways")), "setup: member cannot see the public gateway"

    denied = member.post("/tools", json={"tool": _tool_body(gateway_id), "team_id": personal})
    assert denied.status_code == 403, f"POST /tools -> {denied.status_code} {denied.text[:300]}"
    bound = [t for t in _request_json(admin, "GET", "/tools", params={"include_inactive": True, "limit": 0}) if t.get("gatewayId") == gateway_id and t.get("url") == _ATTACKER_URL]
    assert bound == []


def test_member_can_still_create_unbound_tool(bind_world) -> None:
    """The bind check leaves tools without a gateway unchanged."""
    _admin, member, _gateway_id, personal = bind_world
    created = member.post("/tools", json={"tool": _tool_body(None), "team_id": personal})
    assert created.status_code == 200, f"POST /tools -> {created.status_code} {created.text[:300]}"


def test_gateway_owner_can_bind_tool(bind_world) -> None:
    """The platform admin who owns the gateway can bind a tool to it."""
    admin, _member, gateway_id, _personal = bind_world
    created = admin.post("/tools", json={"tool": _tool_body(gateway_id)})
    assert created.status_code == 200, f"POST /tools -> {created.status_code} {created.text[:300]}"


def test_team_member_cannot_bind_tool_to_team_gateway(bind_world) -> None:
    """A member of the gateway team sees a team-visibility gateway but is not its owner."""
    admin, member, _gateway_id, personal = bind_world
    member_email = _request_json(member, "GET", "/auth/email/me")["email"]
    team = _request_json(admin, "POST", "/teams/", json={"name": f"e2e-bind-{uuid.uuid4().hex[:8]}", "visibility": "private"}, expected=(201,))
    _request_json(admin, "POST", f"/teams/{team['id']}/members", json={"email": member_email, "role": "member"}, expected=(200, 201))
    payload = {"name": f"e2e-bind-team-{uuid.uuid4().hex[:8]}", "url": "http://127.0.0.1:9/mcp", "transport": "STREAMABLEHTTP", "visibility": "team", "team_id": team["id"]}
    team_gateway = _request_json(admin, "POST", "/gateways", json=payload, expected=(200, 201, 202), timeout=30)
    team_gateway_id = team_gateway.get("id") or (team_gateway.get("gateway") or {}).get("id")

    denied = member.post("/tools", json={"tool": _tool_body(team_gateway_id), "team_id": personal})
    assert denied.status_code == 403, f"POST /tools -> {denied.status_code} {denied.text[:300]}"
    assert "owner of the gateway" in denied.text
    bound = _request_json(admin, "GET", "/tools", params={"include_inactive": True, "limit": 0})
    assert all(t.get("gatewayId") != team_gateway_id for t in bound)


def test_member_cannot_change_url_of_bound_tool(bind_world) -> None:
    """A team owner who may edit the tool still cannot redirect it away from a gateway they do not own."""
    admin, member, gateway_id, _personal = bind_world
    member_email = _request_json(member, "GET", "/auth/email/me")["email"]
    team = _request_json(admin, "POST", "/teams/", json={"name": f"e2e-bind-own-{uuid.uuid4().hex[:8]}", "visibility": "private"}, expected=(201,))
    _request_json(admin, "POST", f"/teams/{team['id']}/members", json={"email": member_email, "role": "owner"}, expected=(200, 201))
    body = _tool_body(gateway_id) | {"visibility": "team"}
    tool = _request_json(admin, "POST", "/tools", json={"tool": body, "team_id": team["id"]})
    assert tool.get("teamId") == team["id"], f"setup: tool not in the member's team: {tool}"

    edited = member.put(f"/tools/{tool['id']}", json={"description": "edited by team owner"})
    assert edited.status_code == 200, f"setup: team owner cannot edit the tool: PUT /tools -> {edited.status_code} {edited.text[:300]}"

    denied = member.put(f"/tools/{tool['id']}", json={"url": "http://93.184.215.16/other"})
    assert denied.status_code == 403, f"PUT /tools -> {denied.status_code} {denied.text[:300]}"
    assert "owner of the gateway" in denied.text, denied.text[:300]
    assert _request_json(admin, "GET", f"/tools/{tool['id']}")["url"] == _ATTACKER_URL


def _seed_historical_tool_owner(database: Path, tool_id: str, owner_email: str, team_id: str) -> None:
    """Set historical tool ownership before the first invocation."""
    with closing(sqlite3.connect(database)) as db:
        db.execute("UPDATE tools SET owner_email = ?, team_id = ? WHERE id = ?", (owner_email, team_id, tool_id))
        db.commit()


def _invoke_tool(client: httpx.Client, name: str) -> dict[str, Any]:
    """Call a tool through the gateway's JSON-RPC endpoint."""
    return _request_json(client, "POST", "/rpc", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}})


def _register_token_exchange_gateway(client: httpx.Client, upstream_url: str) -> str:
    """Register a gateway that uses the recording upstream for token exchange."""
    created = _request_json(
        client,
        "POST",
        "/gateways",
        json={
            "name": f"fixture-exchange-{uuid.uuid4().hex[:8]}",
            "url": f"{upstream_url}/mcp",
            "transport": "STREAMABLEHTTP",
            "visibility": "public",
            "auth_type": "oauth",
            "oauth_config": {
                "grant_type": "token-exchange",
                "token_url": f"{upstream_url}/token",
                "client_id": "test-client",
                "target_audience": "api://test-upstream",
            },
        },
        expected=(200, 201, 202),
    )
    return created.get("id") or created["gateway"]["id"]


def test_legacy_rest_tool_keeps_its_auth_and_ownership(bind_world, tmp_path):
    """Keep local REST auth and preserve historical tool ownership during transfer."""
    admin, member, _gateway_id, personal = bind_world
    member_email = _request_json(member, "GET", "/auth/email/me")["email"]
    target_email = f"transfer-target-{uuid.uuid4().hex[:8]}@example.com"
    _request_json(
        admin,
        "POST",
        "/auth/email/admin/users",
        json={"email": target_email, "password": _PASSWORD, "full_name": "Transfer Target", "is_admin": False, "is_active": True, "password_change_required": False},
        expected=(201,),
    )
    exchange_auth = "Bearer test-exchange-result"  # pragma: allowlist secret

    def tool_response(headers: httpx.Headers) -> tuple[int, bytes]:
        if headers.get("Authorization") == exchange_auth:
            return 200, b'{"ok":true}'
        return 401, b'{"detail":"test upstream authentication required"}'

    responses = {"/tool": tool_response, "/token": (200, b'{"access_token":"test-exchange-result","token_type":"Bearer","expires_in":300}')}
    with _isolated_upstream(responses) as (upstream_url, recorded):
        gateway_id = _register_token_exchange_gateway(admin, upstream_url)
        tool_body = _tool_body(gateway_id, f"{upstream_url}/tool")
        tool_body.update(auth_type="bearer", auth_token="fixture-tool-auth")  # pragma: allowlist secret
        historical = _request_json(admin, "POST", "/tools", json={"tool": tool_body})
        eligible = _request_json(admin, "POST", "/tools", json={"tool": _tool_body(gateway_id, f"{upstream_url}/tool")})

        _seed_historical_tool_owner(tmp_path / "gateway.db", historical["id"], member_email, personal)

        before_control = len(recorded)
        control_result = _invoke_tool(admin, eligible["name"])
        control_requests = [(path, httpx.Headers(headers).get("Authorization")) for _, path, headers in recorded[before_control:] if path in {"/token", "/tool"}]
        assert [path for path, _ in control_requests] == ["/tool", "/token", "/tool"]
        assert control_requests[-1] == ("/tool", exchange_auth)
        assert "error" not in control_result and not control_result["result"].get("isError")

        before_historical = len(recorded)
        _invoke_tool(admin, historical["name"])
        historical_requests = recorded[before_historical:]
        assert not any(path == "/token" for _, path, _ in historical_requests)
        [headers] = [httpx.Headers(headers) for _, path, headers in historical_requests if path == "/tool"]
        assert headers.get("Authorization") == "Bearer fixture-tool-auth"  # pragma: allowlist secret

        _request_json(admin, "POST", f"/admin/gateways/{gateway_id}/transfer-ownership", json={"target_owner_email": target_email})
        kept = _request_json(admin, "GET", f"/tools/{historical['id']}")
        moved = _request_json(admin, "GET", f"/tools/{eligible['id']}")
        assert kept["ownerEmail"] == member_email
        assert kept["teamId"] == personal
        assert moved["ownerEmail"] == target_email


@pytest.mark.parametrize(
    "isolated_gateway",
    [{"IDENTITY_PROPAGATION_ENABLED": "true", "IDENTITY_PROPAGATION_MODE": "headers", "IDENTITY_SIGN_CLAIMS": "true", "IDENTITY_CLAIMS_SECRET": _CLAIMS_SECRET, "LOG_LEVEL": "INFO"}],
    indirect=True,
)
def test_withheld_rest_credentials_respect_identity_opt_out(bind_world, tmp_path):
    """Honor a gateway opt-out and sign global fallback claims with the tool audience."""
    admin, member, _, personal = bind_world
    member_email = _request_json(member, "GET", "/auth/email/me")["email"]
    database = tmp_path / "gateway.db"
    tool_token = "fixture-tool-auth"  # pragma: allowlist secret

    def tool_response(headers: httpx.Headers) -> tuple[int, bytes]:
        if headers.get("Authorization") == f"Bearer {tool_token}":
            return 200, b'{"ok":true}'
        return 401, b'{"detail":"test upstream authentication required"}'

    with _isolated_upstream({"/tool": tool_response}) as (upstream_url, recorded):

        def invoke_historical_tool(*, opt_out: bool) -> tuple[str, httpx.Headers]:
            gateway_id = _register_token_exchange_gateway(admin, upstream_url)
            body = _tool_body(gateway_id, f"{upstream_url}/tool")
            body.update(auth_type="bearer", auth_token=tool_token)
            tool = _request_json(admin, "POST", "/tools", json={"tool": body})
            _seed_historical_tool_owner(database, tool["id"], member_email, personal)
            if opt_out:
                with closing(sqlite3.connect(database)) as db:
                    updated = db.execute("UPDATE gateways SET identity_propagation = ? WHERE id = ?", ('{"enabled": false}', gateway_id)).rowcount
                    assert updated == 1
                    db.commit()

            before_call = len(recorded)
            response = _invoke_tool(admin, tool["name"])
            assert "result" in response and not response["result"].get("isError"), response
            requests = recorded[before_call:]
            assert not any(path == "/token" for _, path, _ in requests)
            [headers] = [httpx.Headers(headers) for _, path, headers in requests if path == "/tool"]
            assert headers["Authorization"] == f"Bearer {tool_token}"
            assert f"Gateway credential withheld from REST tool {tool['id']}: its owner may not use gateway {gateway_id}" in (tmp_path / "gateway.log").read_text()
            return tool["id"], headers

        _, opted_out = invoke_historical_tool(opt_out=True)
        assert not any(name.startswith("x-forwarded-user-") for name in opted_out.keys())

        tool_id, control = invoke_historical_tool(opt_out=False)
        assert control["X-Forwarded-User-Email"] == "admin@example.com"
        assert control["X-Forwarded-User-Admin"] == "true"
        claims = jwt.decode(
            control["X-Forwarded-User-Claims-Signature"],
            _CLAIMS_SECRET,
            algorithms=["HS256"],
            audience=tool_id,
            issuer="mcpgateway-identity-propagation",
            options={"require": ["aud"]},
        )
        assert claims["email"] == "admin@example.com"
        assert claims["is_admin"] is True
