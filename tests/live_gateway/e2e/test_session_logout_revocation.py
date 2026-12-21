# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_session_logout_revocation.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Live-gateway black-box tests for session revocation on logout.

``POST /auth/logout`` revokes the session token. The next request with that token must be
refused, also on routes that authenticate from the auth cache, such as ``GET /auth/email/me``.
The gateway runs with its default in-memory auth cache, so a cached "not revoked" context
would keep the token usable until the cache TTL expires.

Every account is created through the HTTP API of a private gateway subprocess
(see ``isolated_gateway``). No Docker stack is required.
"""

# Future
from __future__ import annotations

# Standard
import uuid

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers
from tests.live_gateway.e2e.test_candidate_credential_handshake import _GatewayFixture, isolated_gateway  # noqa: F401  pylint: disable=unused-import

pytestmark = pytest.mark.e2e

_PASSWORD = "E2eLogoutRevoke!42-privileged"  # pragma: allowlist secret


def _login(gateway: _GatewayFixture, *, is_admin: bool) -> str:
    """Create a user through the admin API, log in, and return the session token."""
    admin, _token, base_url, _key = gateway
    email = f"logout-{uuid.uuid4().hex[:8]}@example.com"
    created = admin.post(
        "/auth/email/admin/users",
        json={"email": email, "password": _PASSWORD, "full_name": "logout", "is_admin": is_admin, "is_active": True, "password_change_required": False},
    )
    assert created.status_code == 201, created.text[:500]
    login = httpx.post(f"{base_url}/auth/email/login", json={"email": email, "password": _PASSWORD}, timeout=20, trust_env=False)
    assert login.status_code == 200, login.text[:500]
    return login.json()["access_token"]


@pytest.mark.parametrize("is_admin", [False, True], ids=["user", "admin"])
def test_logged_out_session_is_refused_on_cached_routes(isolated_gateway: _GatewayFixture, is_admin: bool) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """After logout, the session token cannot read the profile or mint an API token."""
    _admin, _token, base_url, _key = isolated_gateway
    session = _login(isolated_gateway, is_admin=is_admin)
    with httpx.Client(base_url=base_url, headers=make_auth_headers(session), timeout=20, trust_env=False) as client:
        assert client.get("/auth/email/me").status_code == 200

        assert client.post("/auth/logout").status_code == 200

        assert client.get("/auth/email/me").status_code == 401
        minted = client.post("/tokens", json={"name": f"after-logout-{uuid.uuid4().hex[:8]}", "expires_in_days": 1})
        assert minted.status_code == 401, minted.text[:500]
