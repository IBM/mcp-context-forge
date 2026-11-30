# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_admin_user_edit_escaping.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Live-gateway black-box test for output encoding in the admin user edit form.

A self-registered user controls ``full_name``. The admin edit fragment must encode it,
so the value cannot break out of the ``value`` attribute.
"""

# Future
from __future__ import annotations

# Standard
from urllib.parse import quote
import uuid

# Third-Party
import pytest

# Local
from tests.live_gateway.e2e.test_candidate_credential_handshake import _GatewayFixture, isolated_gateway  # noqa: F401  pylint: disable=unused-import

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.parametrize("isolated_gateway", [{"PUBLIC_REGISTRATION_ENABLED": "true", "EMAIL_AUTH_ENABLED": "true"}], ids=["public-registration"], indirect=True),
]

_PASSWORD = "E2eEditEscape!42"  # pragma: allowlist secret
_BREAKOUT = '"><b id="cfmarker">x</b><input value="'


def test_admin_user_edit_form_encodes_self_registered_full_name(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """A breakout ``full_name`` from public registration stays inside the edit form attribute."""
    admin, _token, _base_url, _key = isolated_gateway
    email = f"edit-escape-{uuid.uuid4().hex[:8]}@example.com"

    registered = admin.post("/auth/email/register", headers={"Authorization": ""}, json={"email": email, "password": _PASSWORD, "full_name": _BREAKOUT})
    assert registered.status_code == 200, registered.text
    assert registered.json()["user"]["full_name"] == _BREAKOUT

    response = admin.get(f"/admin/users/{quote(email, safe='')}/edit", headers={"HX-Request": "true"})

    assert response.status_code == 200, response.text[:500]
    assert '<b id="cfmarker">' not in response.text
    assert 'name="full_name" value="&quot;&gt;&lt;b id=&quot;cfmarker&quot;&gt;x&lt;/b&gt;&lt;input value=&quot;"' in response.text
