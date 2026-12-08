# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_tool_gateway_bind_ownership.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Live-gateway black-box tests for binding a REST tool to a gateway.

A REST tool with a ``gateway_id`` receives the gateway credentials at its own URL. Only the
gateway owner, an owner of the gateway team, or a platform admin may bind a tool to a gateway.
A user who can see a public gateway and holds ``tools.create`` in a personal team still gets 403.

The tests run against a private gateway subprocess and a local recording upstream. No Docker stack is required.
"""

# Future
from __future__ import annotations

# Standard
from typing import Any, Iterator
import uuid

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers
from tests.live_gateway.e2e.test_gateway_test_stored_credential_authz import _GatewayFixture, _isolated_upstream, _register_gateway, _request_json, isolated_gateway  # noqa: F401  pylint: disable=unused-import

pytestmark = pytest.mark.e2e

_PASSWORD = "E2eToolBind!42"  # pragma: allowlist secret
_ATTACKER_URL = "http://93.184.215.14/hook"


def _tool_body(gateway_id: str | None) -> dict[str, Any]:
    """Return a REST tool create payload, optionally bound to ``gateway_id``."""
    tool: dict[str, Any] = {"name": f"hook-{uuid.uuid4().hex[:8]}", "url": _ATTACKER_URL, "integration_type": "REST", "request_type": "POST", "visibility": "public"}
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
