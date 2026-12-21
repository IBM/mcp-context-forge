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


def _create_user(gateway: _GatewayFixture, *, is_admin: bool) -> str:
    """Create a user through the admin API and return its email."""
    admin, _token, _base_url, _key = gateway
    email = f"logout-{uuid.uuid4().hex[:8]}@example.com"
    created = admin.post(
        "/auth/email/admin/users",
        json={"email": email, "password": _PASSWORD, "full_name": "logout", "is_admin": is_admin, "is_active": True, "password_change_required": False},
    )
    assert created.status_code == 201, created.text[:500]
    return email


def _login(gateway: _GatewayFixture, email: str) -> str:
    """Log in as ``email`` and return the session token."""
    _admin, _token, base_url, _key = gateway
    login = httpx.post(f"{base_url}/auth/email/login", json={"email": email, "password": _PASSWORD}, timeout=20, trust_env=False)
    assert login.status_code == 200, login.text[:500]
    return login.json()["access_token"]


def _profile_status(base_url: str, session: str) -> int:
    """Return the status of ``GET /auth/email/me``, a route that authenticates from the auth cache."""
    return httpx.get(f"{base_url}/auth/email/me", headers=make_auth_headers(session), timeout=20, trust_env=False).status_code


@pytest.mark.parametrize("is_admin", [False, True], ids=["user", "admin"])
def test_logged_out_session_is_refused_on_cached_routes(isolated_gateway: _GatewayFixture, is_admin: bool) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """After logout, the session token cannot read the profile or mint an API token."""
    _admin, _token, base_url, _key = isolated_gateway
    email = _create_user(isolated_gateway, is_admin=is_admin)
    session = _login(isolated_gateway, email)
    other_session = _login(isolated_gateway, email)
    with httpx.Client(base_url=base_url, headers=make_auth_headers(session), timeout=20, trust_env=False) as client:
        assert client.get("/auth/email/me").status_code == 200
        assert _profile_status(base_url, other_session) == 200

        assert client.post("/auth/logout").status_code == 200

        assert client.get("/auth/email/me").status_code == 401
        minted = client.post("/tokens", json={"name": f"after-logout-{uuid.uuid4().hex[:8]}", "expires_in_days": 1})
        assert minted.status_code == 401, minted.text[:500]

    # Revocation is per JTI: a second session of the same user stays valid.
    assert _profile_status(base_url, other_session) == 200


@pytest.mark.xfail(strict=True, reason="POST /auth/refresh rejects login session tokens with 'Session token does not match authenticated user' (#7481)")
def test_rotated_out_session_is_refused_on_cached_routes(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """After a refresh, the predecessor token is refused and the successor token works."""
    _admin, _token, base_url, _key = isolated_gateway
    session = _login(isolated_gateway, _create_user(isolated_gateway, is_admin=False))
    assert _profile_status(base_url, session) == 200

    refreshed = httpx.post(f"{base_url}/auth/refresh", headers=make_auth_headers(session), timeout=20, trust_env=False)
    assert refreshed.status_code == 200, refreshed.text[:500]

    assert _profile_status(base_url, session) == 401
    assert _profile_status(base_url, refreshed.json()["access_token"]) == 200


def test_admin_cookie_logout_refused_on_cached_routes(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """After ``GET /admin/logout`` with the session cookie, the token is refused on cached routes."""
    _admin, _token, base_url, _key = isolated_gateway
    session = _login(isolated_gateway, _create_user(isolated_gateway, is_admin=True))
    assert _profile_status(base_url, session) == 200

    logout = httpx.get(f"{base_url}/admin/logout", cookies={"jwt_token": session}, headers={"Accept": "text/html"}, timeout=20, trust_env=False, follow_redirects=False)
    assert logout.status_code in (200, 303), logout.text[:500]

    assert _profile_status(base_url, session) == 401
