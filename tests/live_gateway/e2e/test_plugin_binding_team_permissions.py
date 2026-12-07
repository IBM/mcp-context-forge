# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_plugin_binding_team_permissions.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Exercise plugin binding authorization through a running gateway.
"""

# Standard
from typing import Any
import uuid

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt
from tests.live_gateway.e2e.test_candidate_credential_handshake import _GatewayFixture, isolated_gateway  # noqa: F401  pylint: disable=unused-import
from tests.live_gateway.e2e.test_global_only_admin_permissions import _Actor, _api

pytestmark = pytest.mark.e2e

_CONFIG = {
    "min_chars": 0,
    "max_chars": 2000,
    "min_tokens": 0,
    "max_tokens": None,
    "chars_per_token": 4,
    "limit_mode": "character",
    "strategy": "truncate",
    "ellipsis": "…",
    "word_boundary": False,
    "max_text_length": 1_000_000,
    "max_structure_size": 10_000,
    "max_recursion_depth": 100,
}


def _policy(team_id: str, *, kind: str, mode: str = "enforce", reference: str | None = None, tool_name: str = "*") -> dict[str, Any]:
    """Return a binding payload for the selected route."""
    policy = {"plugin_id": "OutputLengthGuardPlugin", "mode": mode, "priority": 50, "config": _CONFIG}
    if kind == "a2a":
        return {**policy, "agent_name": "*"}
    return {"teams": {team_id: {"policies": [{**policy, "tool_names": [tool_name], "binding_reference_id": reference}]}}}


@pytest.mark.parametrize("kind", ["tool", "a2a"])
@pytest.mark.parametrize("token_use", ["session", "api"])
def test_binding_mutations_require_target_team_permission(isolated_gateway: _GatewayFixture, kind: str, token_use: str) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """Permission in team A cannot authorize mutation of team B bindings."""
    actor = _Actor(isolated_gateway)
    target = _api(actor.admin, "POST", "/teams/", json={"name": f"target-{uuid.uuid4().hex[:8]}", "visibility": "private"})["id"]
    foreign = _api(actor.admin, "POST", "/teams/", json={"name": f"foreign-{uuid.uuid4().hex[:8]}", "visibility": "private"})["id"]
    _api(actor.admin, "POST", f"/teams/{target}/members", json={"email": actor.email, "role": "member"})
    path = "/v1/tools/plugin_bindings" if kind == "tool" else "/v1/a2a-agents/plugin-bindings"
    reference = uuid.uuid4().hex

    def upsert(client: httpx.Client, team: str, *, mode: str = "enforce", expected: tuple[int, ...] = (200,)) -> Any:
        """Submit a policy and check the response status."""
        return _api(client, "POST", f"{path}/", params={"team_id": team} if kind == "a2a" else {}, json=_policy(team, kind=kind, mode=mode, reference=reference), expected=expected)

    created = upsert(actor.admin, target)
    binding_id = created["bindings"][0]["id"] if kind == "tool" else created["id"]
    foreign_created = upsert(actor.admin, foreign)
    foreign_id = foreign_created["bindings"][0]["id"] if kind == "tool" else foreign_created["id"]
    token = make_test_jwt(actor.email, teams=[actor.team_id, target], token_use=token_use, secret=actor.key, algorithm="HS256", include_email_claim=True)
    with httpx.Client(base_url=actor.base_url, headers=make_auth_headers(token), timeout=30, trust_env=False) as client:
        upsert(client, target, mode="disabled", expected=(403,))
        readable = _api(client, "GET", f"{path}/{target}")["bindings"]
        assert [binding["id"] for binding in readable] == [binding_id]
        assert readable[0]["config"] == _CONFIG
        listed = _api(client, "GET", f"{path}/")["bindings"]
        assert [binding["id"] for binding in listed] == [binding_id]
        assert listed[0]["config"] == _CONFIG
        if kind == "tool":
            filtered = _api(client, "GET", f"{path}/", params={"binding_reference_id": reference})["bindings"]
            assert [binding["id"] for binding in filtered] == [binding_id]
            assert filtered[0]["config"] == _CONFIG
        actor.grant(["tools.manage_plugins", "tools.read"], scope="team")
        upsert(client, target, mode="disabled", expected=(403,))
        _api(client, "DELETE", f"{path}/{binding_id}", expected=(403,))
        _api(client, "DELETE", f"{path}/{foreign_id}", expected=(403,))
        upsert(client, foreign, mode="disabled", expected=(403,))
        assert _api(actor.admin, "GET", f"{path}/{target}")["bindings"][0]["mode"] == "enforce"
        if kind == "tool":
            mixed = _policy(actor.team_id, kind=kind, reference=reference)
            mixed["teams"].update(_policy(target, kind=kind, mode="disabled", reference=reference)["teams"])
            _api(client, "POST", f"{path}/", json=mixed, expected=(403,))
            assert _api(actor.admin, "GET", f"{path}/{actor.team_id}")["bindings"] == []
        own = upsert(client, actor.team_id)
        own_id = own["bindings"][0]["id"] if kind == "tool" else own["id"]
        if kind == "tool":
            deleted = _api(client, "DELETE", f"{path}/", params={"binding_reference_id": reference})
            assert {binding["id"] for binding in deleted["bindings"]} == {own_id}
            assert _api(actor.admin, "GET", f"{path}/{target}")["bindings"][0]["id"] == binding_id
            # A shared reference cannot prune policies in another team during an upsert.
            _api(client, "POST", f"{path}/", json=_policy(actor.team_id, kind=kind, reference=reference, tool_name="other"))
            assert _api(actor.admin, "GET", f"{path}/{target}")["bindings"][0]["id"] == binding_id
        else:
            _api(client, "DELETE", f"{path}/{own_id}")
        role = _api(actor.admin, "POST", "/rbac/roles", json={"name": f"target-manager-{uuid.uuid4().hex[:8]}", "scope": "team", "permissions": ["tools.manage_plugins"]})
        _api(actor.admin, "POST", f"/rbac/users/{actor.email}/roles", json={"role_id": role["id"], "scope": "team", "scope_id": target})
        upsert(client, target, mode="disabled")
        _api(client, "DELETE", f"{path}/{binding_id}")
        assert _api(actor.admin, "GET", f"{path}/{target}")["bindings"] == []
        actor.grant(["tools.manage_plugins"], scope="global")
        upsert(client, target)
        upsert(client, foreign, expected=(403,))
    with httpx.Client(base_url=actor.base_url, timeout=30, trust_env=False) as unauthenticated:
        upsert(unauthenticated, target, expected=(401,))
        _api(unauthenticated, "DELETE", f"{path}/{binding_id}", expected=(401,))
