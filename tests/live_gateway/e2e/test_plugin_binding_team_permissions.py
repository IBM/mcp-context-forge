# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_plugin_binding_team_permissions.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Exercise plugin binding authorization through a running gateway.
"""

# Standard
from dataclasses import dataclass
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
        return {**policy, "agent_name": "*", "binding_reference_id": reference}
    return {"teams": {team_id: {"policies": [{**policy, "tool_names": [tool_name], "binding_reference_id": reference}]}}}


@dataclass
class _BindingCase:
    """HTTP clients and isolated binding targets for one scenario."""

    actor: _Actor
    kind: str
    target: str
    foreign: str
    reference: str

    @property
    def path(self) -> str:
        """Return the binding collection route."""
        return "/v1/tools/plugin_bindings" if self.kind == "tool" else "/v1/a2a-agents/plugin-bindings"

    def upsert(self, client: httpx.Client, team: str, *, mode: str = "enforce", expected: tuple[int, ...] = (200,), tool_name: str = "*") -> dict[str, Any]:
        """Submit a binding through the selected HTTP route."""
        return _api(
            client,
            "POST",
            f"{self.path}/",
            params={"team_id": team} if self.kind == "a2a" else {},
            json=_policy(team, kind=self.kind, mode=mode, reference=self.reference, tool_name=tool_name),
            expected=expected,
        )

    def binding_id(self, body: dict[str, Any]) -> str:
        """Return the ID from the selected route's response envelope."""
        return body["bindings"][0]["id"] if self.kind == "tool" else body["id"]

    def bindings(self, team: str) -> list[dict[str, Any]]:
        """Read a team's bindings with the unrestricted admin client."""
        return _api(self.actor.admin, "GET", f"{self.path}/{team}")["bindings"]

    def client(self, token_use: str = "api", *, teams: list[str] | None = None, permissions: list[str] | None = None) -> httpx.Client:
        """Return an authenticated client with explicit token scope."""
        token = make_test_jwt(
            self.actor.email,
            teams=[self.actor.team_id, self.target] if teams is None else teams,
            token_use=token_use,
            scopes={"permissions": permissions} if permissions is not None else None,
            secret=self.actor.key,
            algorithm="HS256",
            include_email_claim=True,
        )
        return httpx.Client(base_url=self.actor.base_url, headers=make_auth_headers(token), timeout=30, trust_env=False)


@pytest.fixture(params=["tool", "a2a"])
def binding_case(isolated_gateway: _GatewayFixture, request: pytest.FixtureRequest) -> _BindingCase:  # noqa: F811  pylint: disable=redefined-outer-name
    """Create an actor, a visible team, and a foreign team through HTTP."""
    actor = _Actor(isolated_gateway)
    target = _api(actor.admin, "POST", "/teams/", json={"name": f"target-{uuid.uuid4().hex[:8]}", "visibility": "private"})["id"]
    foreign = _api(actor.admin, "POST", "/teams/", json={"name": f"foreign-{uuid.uuid4().hex[:8]}", "visibility": "private"})["id"]
    _api(actor.admin, "POST", f"/teams/{target}/members", json={"email": actor.email, "role": "member"})
    return _BindingCase(actor, request.param, target, foreign, uuid.uuid4().hex)


@pytest.mark.parametrize("token_use", ["session", "api"])
def test_cross_team_mutations_preserve_bindings(binding_case: _BindingCase, token_use: str) -> None:
    """Permission in one team cannot authorize writes in another team."""
    case = binding_case
    case.upsert(case.actor.admin, case.target)
    case.upsert(case.actor.admin, case.foreign)
    target_before, foreign_before = case.bindings(case.target), case.bindings(case.foreign)
    case.actor.grant(["tools.manage_plugins", "tools.read"], scope="team")
    with case.client(token_use) as client:
        for team, bindings in [(case.target, target_before), (case.foreign, foreign_before)]:
            case.upsert(client, team, mode="disabled", expected=(403,))
            _api(client, "DELETE", f"{case.path}/{bindings[0]['id']}", expected=(403,))
        if case.kind == "tool":
            mixed = _policy(case.actor.team_id, kind="tool", reference=case.reference)
            mixed["teams"].update(_policy(case.target, kind="tool", mode="disabled", reference=case.reference)["teams"])
            _api(client, "POST", f"{case.path}/", json=mixed, expected=(403,))
            assert case.bindings(case.actor.team_id) == []
    assert case.bindings(case.target) == target_before
    assert case.bindings(case.foreign) == foreign_before


@pytest.mark.parametrize("token_use", ["session", "api"])
def test_binding_reads_enforce_visibility(binding_case: _BindingCase, token_use: str) -> None:
    """Read permission exposes configuration only within the token's visible teams."""
    case = binding_case
    binding_id = case.binding_id(case.upsert(case.actor.admin, case.target))
    case.upsert(case.actor.admin, case.foreign)
    with case.client(token_use) as client:
        for suffix, params in [(f"/{case.target}", {}), ("/", {}), ("/", {"binding_reference_id": case.reference})]:
            bindings = _api(client, "GET", case.path + suffix, params=params)["bindings"]
            assert [binding["id"] for binding in bindings] == [binding_id]
            assert bindings[0]["config"] == _CONFIG
        if case.kind == "tool":
            _api(client, "GET", f"{case.path}/{case.foreign}", expected=(403,))
        else:
            assert _api(client, "GET", f"{case.path}/{case.foreign}")["bindings"] == []
    with case.client(token_use, permissions=["tools.execute"]) as client:
        _api(client, "GET", f"{case.path}/", expected=(403,))
        _api(client, "GET", f"{case.path}/{case.target}", expected=(403,))


def test_public_only_api_tokens_cannot_read_team_bindings(binding_case: _BindingCase) -> None:
    """Public-only API tokens cannot read team configuration through any list route."""
    case = binding_case
    case.upsert(case.actor.admin, case.target)
    with case.client(teams=[]) as client:
        if case.kind == "tool":
            _api(client, "GET", f"{case.path}/{case.target}", expected=(403,))
        else:
            assert _api(client, "GET", f"{case.path}/{case.target}")["bindings"] == []
        for params in [{}, {"binding_reference_id": case.reference}]:
            assert _api(client, "GET", f"{case.path}/", params=params)["bindings"] == []


@pytest.mark.parametrize("token_use", ["session", "api"])
def test_reference_deletion_preserves_unmanaged_teams(binding_case: _BindingCase, token_use: str) -> None:
    """Reference deletion removes only bindings in teams with management permission."""
    case = binding_case
    case.upsert(case.actor.admin, case.target)
    case.upsert(case.actor.admin, case.foreign)
    target_before, foreign_before = case.bindings(case.target), case.bindings(case.foreign)
    case.actor.grant(["tools.manage_plugins", "tools.read"], scope="team")
    with case.client(token_use) as client:
        own_id = case.binding_id(case.upsert(client, case.actor.team_id))
        deleted = _api(client, "DELETE", f"{case.path}/", params={"binding_reference_id": case.reference})
        assert {binding["id"] for binding in deleted["bindings"]} == {own_id}
    assert case.bindings(case.actor.team_id) == []
    assert case.bindings(case.target) == target_before
    assert case.bindings(case.foreign) == foreign_before


@pytest.mark.parametrize("token_use", ["session", "api"])
def test_target_team_and_global_management_grants(binding_case: _BindingCase, token_use: str) -> None:
    """Target-team grants permit writes while global grants preserve token visibility."""
    case = binding_case
    role = _api(case.actor.admin, "POST", "/rbac/roles", json={"name": f"target-manager-{uuid.uuid4().hex[:8]}", "scope": "team", "permissions": ["tools.manage_plugins"]})
    _api(case.actor.admin, "POST", f"/rbac/users/{case.actor.email}/roles", json={"role_id": role["id"], "scope": "team", "scope_id": case.target})
    with case.client(token_use) as client:
        binding_id = case.binding_id(case.upsert(client, case.target))
        _api(client, "DELETE", f"{case.path}/{binding_id}")
        assert case.bindings(case.target) == []
        case.actor.grant(["tools.manage_plugins"], scope="global")
        case.upsert(client, case.target)
        case.upsert(client, case.foreign, expected=(403,))


def test_tool_upsert_pruning_preserves_other_teams(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """A shared reference cannot prune policies in another team."""
    actor = _Actor(isolated_gateway)
    target = _api(actor.admin, "POST", "/teams/", json={"name": f"prune-{uuid.uuid4().hex[:8]}", "visibility": "private"})["id"]
    case = _BindingCase(actor, "tool", target, target, uuid.uuid4().hex)
    case.upsert(actor.admin, target)
    before = case.bindings(target)
    actor.grant(["tools.manage_plugins"], scope="team")
    with case.client(teams=[actor.team_id]) as client:
        case.upsert(client, actor.team_id, tool_name="other")
    assert case.bindings(target) == before


def test_unauthenticated_binding_requests_are_rejected(binding_case: _BindingCase) -> None:
    """Binding routes require authentication before reads or writes."""
    case = binding_case
    binding_id = case.binding_id(case.upsert(case.actor.admin, case.target))
    with httpx.Client(base_url=case.actor.base_url, timeout=30, trust_env=False) as client:
        case.upsert(client, case.target, expected=(401,))
        _api(client, "DELETE", f"{case.path}/{binding_id}", expected=(401,))
        _api(client, "DELETE", f"{case.path}/", params={"binding_reference_id": case.reference}, expected=(401,))
        _api(client, "GET", f"{case.path}/", expected=(401,))
