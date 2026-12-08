# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/a2a/test_a2a_tool_scope_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box checks that the tool of an A2A agent stays in the team and owner of the agent (#7668).
"""

# Standard
import uuid

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt
from tests.live_gateway.a2a.test_a2a_fetch_card_e2e import gateway  # noqa: F401  # pylint: disable=unused-import

pytestmark = pytest.mark.e2e


def _request(gateway, method, path, **kwargs):  # noqa: F811
    """Send one request to the gateway with an admin token."""
    base, key = gateway
    token = make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=key, algorithm="HS256")
    with httpx.Client(base_url=base, timeout=30, trust_env=False, follow_redirects=True) as client:
        return client.request(method, path, headers=make_auth_headers(token), **kwargs)


def _team(gateway, name):  # noqa: F811
    """Create a team and return its id."""
    created = _request(gateway, "POST", "/teams", json={"name": name, "visibility": "private"})
    assert created.status_code in (200, 201), created.text
    return created.json()["id"]


def _register(gateway, name, endpoint_url, visibility, team_id=None):  # noqa: F811
    """Register an agent and return the response."""
    body = {"name": name, "endpoint_url": endpoint_url, "agent_type": "generic", "protocol_version": "1.0", "capabilities": {}}
    return _request(gateway, "POST", "/a2a", json={"agent": body, "team_id": team_id, "visibility": visibility})


def _a2a_tools(gateway, slug):  # noqa: F811
    """Return the tools of the agents with this slug, by team id."""
    listed = _request(gateway, "GET", "/tools", params={"include_inactive": "true", "limit": 0})
    assert listed.status_code == 200, listed.text
    body = listed.json()
    tools = body if isinstance(body, list) else body.get("items", body.get("tools", []))
    return {tool["teamId"]: tool for tool in tools if tool["originalName"] == f"a2a_{slug}"}


def test_same_agent_name_in_two_teams_gets_two_tools(gateway):  # noqa: F811
    """Each team gets its own tool with its own endpoint. A delete leaves the tool of the other team."""
    suffix = uuid.uuid4().hex[:8]
    team_a, team_b = _team(gateway, f"team-a-{suffix}"), _team(gateway, f"team-b-{suffix}")

    created_a = _register(gateway, f"router-{suffix}", "http://127.0.0.1:9/team-a", "team", team_a)
    created_b = _register(gateway, f"router-{suffix}", "http://127.0.0.1:9/team-b", "team", team_b)
    assert created_a.status_code == 201, created_a.text
    assert created_b.status_code == 201, created_b.text
    agent_a, agent_b = created_a.json(), created_b.json()

    tools = _a2a_tools(gateway, agent_a["slug"])
    assert set(tools) == {team_a, team_b}
    assert (tools[team_a]["id"], tools[team_a]["url"]) == (agent_a["toolId"], "http://127.0.0.1:9/team-a")
    assert (tools[team_b]["id"], tools[team_b]["url"]) == (agent_b["toolId"], "http://127.0.0.1:9/team-b")

    deleted = _request(gateway, "DELETE", f"/a2a/{agent_a['id']}")
    assert deleted.status_code in (200, 204), deleted.text

    remaining = _a2a_tools(gateway, agent_a["slug"])
    assert list(remaining) == [team_b]
    assert remaining[team_b]["id"] == agent_b["toolId"]


def test_public_tool_name_taken_returns_a_generic_conflict(gateway):  # noqa: F811
    """A public agent whose tool name a public tool already holds gets 409, and the response names no other tool."""
    suffix = uuid.uuid4().hex[:8]
    plain = _request(
        gateway,
        "POST",
        "/tools",
        json={"tool": {"name": f"a2a-router-{suffix}", "url": "http://127.0.0.1:9/plain", "integration_type": "REST", "request_type": "POST", "visibility": "public"}},
    )
    assert plain.status_code in (200, 201), plain.text

    conflict = _register(gateway, f"router_{suffix}", "http://127.0.0.1:9/agent", "public")

    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"] == f"Agent 'router_{suffix}' was not registered because its tool name conflicts with an existing tool. Change the agent name."
    assert plain.json()["id"] not in conflict.text


def test_two_own_tools_with_the_stored_name_return_a_generic_conflict(gateway):  # noqa: F811
    """Two private tools of the caller that store the same name give 409, not 500."""
    suffix = uuid.uuid4().hex[:8]
    for name in (f"a2a_r{suffix}", f"a2a-r{suffix}"):
        plain = _request(gateway, "POST", "/tools", json={"tool": {"name": name, "url": "http://127.0.0.1:9/plain", "integration_type": "REST", "request_type": "POST", "visibility": "private"}})
        assert plain.status_code in (200, 201), plain.text

    conflict = _register(gateway, f"r{suffix}", "http://127.0.0.1:9/agent", "private")

    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"] == f"Agent 'r{suffix}' was not registered because its tool name conflicts with an existing tool. Change the agent name."
