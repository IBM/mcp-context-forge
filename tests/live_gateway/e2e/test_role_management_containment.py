# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_role_management_containment.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Live-gateway black-box tests for role management authorization.

Role writes need ``admin.user_management``. The caller must also hold every effective permission
of the role it creates, changes, assigns or deletes. A delegate with only ``admin.security_audit``
or ``admin.system_config`` cannot change roles. ``/compliance/*`` needs ``admin.security_audit``.
"""

# Future
from __future__ import annotations

import uuid

# Third-Party
import pytest

# Local
from tests.live_gateway.e2e.test_candidate_credential_handshake import _GatewayFixture, isolated_gateway  # noqa: F401  pylint: disable=unused-import
from tests.live_gateway.e2e.test_global_only_admin_permissions import _Actor, _api

pytestmark = pytest.mark.e2e


class _Delegate(_Actor):
    """A non-admin actor with one custom global role."""

    def __init__(self, gateway: _GatewayFixture, permissions: list[str]) -> None:
        """Create the actor and grant a global role that holds ``permissions``."""
        super().__init__(gateway)
        self.role_id = _api(self.admin, "POST", "/rbac/roles", json={"name": f"delegate-{uuid.uuid4().hex[:8]}", "scope": "global", "permissions": permissions})["id"]
        _api(self.admin, "POST", f"/rbac/users/{self.email}/roles", json={"role_id": self.role_id, "scope": "global"})

    def role_permissions(self, role_id: str) -> list[str]:
        """Read a role's permissions as the platform admin."""
        return sorted(_api(self.admin, "GET", f"/rbac/roles/{role_id}")["permissions"])


def test_audit_delegate_cannot_rewrite_own_role_to_wildcard(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """An ``admin.security_audit``-only delegate cannot rewrite its role to ``*`` or reach role administration."""
    actor = _Delegate(isolated_gateway, ["admin.security_audit"])
    with actor.client() as client:
        _api(client, "PUT", f"/rbac/roles/{actor.role_id}", expected=(403,), json={"permissions": ["*"]})
        _api(client, "POST", "/rbac/roles", expected=(403,), json={"name": f"minted-{uuid.uuid4().hex[:8]}", "scope": "global", "permissions": ["*"]})
        _api(client, "GET", "/rbac/roles", expected=(403,))
    assert actor.role_permissions(actor.role_id) == ["admin.security_audit"]


def test_config_delegate_cannot_delete_roles(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """An ``admin.system_config``-only delegate cannot delete a custom role."""
    actor = _Delegate(isolated_gateway, ["admin.system_config"])
    other = _api(actor.admin, "POST", "/rbac/roles", json={"name": f"other-{uuid.uuid4().hex[:8]}", "scope": "global", "permissions": ["tools.read"]})["id"]
    with actor.client() as client:
        _api(client, "DELETE", f"/rbac/roles/{other}", expected=(403,))
    assert actor.role_permissions(other) == ["tools.read"]


def test_user_manager_cannot_grant_beyond_own_permissions(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """An ``admin.user_management`` delegate cannot mint, inherit or assign permissions it lacks."""
    actor = _Delegate(isolated_gateway, ["admin.user_management", "tools.read"])
    with actor.client() as client:
        _api(client, "POST", "/rbac/roles", expected=(403,), json={"name": f"minted-{uuid.uuid4().hex[:8]}", "scope": "global", "permissions": ["*"]})
        _api(client, "PUT", f"/rbac/roles/{actor.role_id}", expected=(403,), json={"inherits_from": actor.platform_admin_role_id})
        _api(client, "POST", f"/rbac/users/{actor.email}/roles", expected=(403,), json={"role_id": actor.platform_admin_role_id, "scope": "global"})
        _api(client, "POST", "/rbac/roles", json={"name": f"subset-{uuid.uuid4().hex[:8]}", "scope": "global", "permissions": ["tools.read"]})
    assert _api(actor.admin, "GET", f"/rbac/roles/{actor.role_id}")["inherits_from"] is None


@pytest.mark.parametrize("permissions,expected", [(["admin.security_audit"], 200), (["admin.user_management"], 403), (["admin.system_config"], 403)])
def test_compliance_requires_security_audit(isolated_gateway: _GatewayFixture, permissions: list[str], expected: int) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """``/compliance/frameworks`` accepts ``admin.security_audit`` only."""
    actor = _Delegate(isolated_gateway, permissions)
    with actor.client() as client:
        _api(client, "GET", "/compliance/frameworks", expected=(expected,))
