# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_token_update_revoke_permission.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Live-gateway black-box tests for the permission needed to deactivate an API token.

Deactivating a token with ``PUT /tokens/{id}`` revokes its JTI, the same effect as
``DELETE /tokens/{id}``. A caller who holds ``tokens.update`` but not ``tokens.revoke`` must be
refused, must not change the token, and the issued bearer must keep working. A caller who holds
both keeps access.

The gateway runs without personal teams or a default global role, so the caller holds only the
permissions granted in each test. Every account and grant is created through the HTTP API of a
private gateway subprocess (see ``isolated_gateway``). No Docker stack is required.
"""

# Future
from __future__ import annotations

# Standard
from typing import Any
import uuid

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt
from tests.live_gateway.e2e.test_candidate_credential_handshake import _GatewayFixture, isolated_gateway  # noqa: F401  pylint: disable=unused-import

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.parametrize(
        "isolated_gateway",
        [{"AUTO_CREATE_PERSONAL_TEAMS": "false", "DEFAULT_USER_ROLE": "no-such-role"}],
        indirect=True,
    ),
]

_PASSWORD = "E2eTokenRevoke!42"  # pragma: allowlist secret
_BASE_PERMISSIONS = ["tokens.create", "tokens.read", "tokens.update", "tools.read"]


def _api(client: httpx.Client, method: str, path: str, *, expected: tuple[int, ...] = (200, 201), **kwargs: Any) -> Any:
    """Send an API request, assert its status and return the JSON body."""
    response = client.request(method, path, **kwargs)
    assert response.status_code in expected, f"{method} {path} returned {response.status_code}: {response.text[:500]}"
    return response.json() if response.content else None


class _Caller:
    """A non-admin user holding only the permissions granted to it."""

    def __init__(self, gateway: _GatewayFixture) -> None:
        """Create the user and grant ``_BASE_PERMISSIONS`` globally."""
        self.admin, _token, self.base_url, self.key = gateway
        self.email = f"token-caller-{uuid.uuid4().hex[:8]}@example.com"
        _api(
            self.admin,
            "POST",
            "/auth/email/admin/users",
            expected=(201,),
            json={"email": self.email, "password": _PASSWORD, "full_name": "caller", "is_admin": False, "is_active": True, "password_change_required": False},
        )
        self.grant(_BASE_PERMISSIONS)

    def grant(self, permissions: list[str]) -> None:
        """Create a global role holding ``permissions`` and grant it to the caller."""
        role = _api(self.admin, "POST", "/rbac/roles", json={"name": f"token-role-{uuid.uuid4().hex[:8]}", "scope": "global", "permissions": permissions})
        _api(self.admin, "POST", f"/rbac/users/{self.email}/roles", json={"role_id": role["id"], "scope": "global", "scope_id": None})

    def client(self) -> httpx.Client:
        """Return a client authenticated as the caller."""
        token = make_test_jwt(self.email, teams=[], secret=self.key, algorithm="HS256", include_email_claim=True)
        return httpx.Client(base_url=self.base_url, headers=make_auth_headers(token), timeout=30, trust_env=False)

    def bearer_status(self, bearer: str) -> int:
        """Return the status of ``GET /tools`` called with an issued token ``bearer``."""
        return httpx.get(f"{self.base_url}/tools", headers=make_auth_headers(bearer), timeout=20, trust_env=False).status_code


def _issue_token(client: httpx.Client) -> tuple[str, str]:
    """Create an API token as ``client`` and return its id and bearer value."""
    body = _api(client, "POST", "/tokens", json={"name": f"revoke-perm-{uuid.uuid4().hex[:8]}", "expires_in_days": 1})
    return body["token"]["id"], body["access_token"]


def test_deactivate_without_revoke_permission_is_refused(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """tokens.update alone cannot deactivate a token, and the issued bearer keeps working."""
    caller = _Caller(isolated_gateway)
    with caller.client() as client:
        token_id, bearer = _issue_token(client)
        assert caller.bearer_status(bearer) == 200

        _api(client, "PUT", f"/tokens/{token_id}", expected=(403,), json={"is_active": False})

        assert caller.bearer_status(bearer) == 200
        assert _api(client, "GET", f"/tokens/{token_id}")["is_active"] is True


def test_other_updates_do_not_need_revoke_permission(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """tokens.update still covers changes that do not deactivate the token."""
    caller = _Caller(isolated_gateway)
    with caller.client() as client:
        token_id, bearer = _issue_token(client)

        _api(client, "PUT", f"/tokens/{token_id}", json={"description": "renamed"})

        assert caller.bearer_status(bearer) == 200


def test_deactivate_with_revoke_permission_revokes_the_bearer(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """With tokens.revoke as well, deactivation succeeds and the bearer is rejected."""
    caller = _Caller(isolated_gateway)
    caller.grant(["tokens.revoke"])
    with caller.client() as client:
        token_id, bearer = _issue_token(client)
        assert caller.bearer_status(bearer) == 200

        assert _api(client, "PUT", f"/tokens/{token_id}", json={"is_active": False})["is_active"] is False

        assert caller.bearer_status(bearer) == 401
