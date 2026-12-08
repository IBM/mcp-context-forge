# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_external_identity_cache_invalidation.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Regression tests for issue #7857: team membership mutations must evict the
external identity cache so an already-seen OIDC token cannot keep stale team
scopes until the cache TTL expires.
"""

# Standard
import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import jwt
import pytest

# First-Party
from mcpgateway.db import EmailTeam, EmailTeamMember
from mcpgateway.services.team_management_service import TeamManagementService
from mcpgateway.utils import verify_credentials as vc

USER_EMAIL = "user-a@example.com"
TEAM_ID = "team-7857"
ISSUER = "https://idp.example.com/realms/test"


class _MutableTeamDirectory:
    """Stand-in for resolve_session_teams(); the test controls the team list."""

    def __init__(self, teams: list[str]) -> None:
        self.teams = teams
        self.build_calls = 0

    async def build(self, provider: Any, claims: dict, token: str, db: Any) -> dict:
        self.build_calls += 1
        return {
            "sub": USER_EMAIL,
            "email": USER_EMAIL,
            "user_id": USER_EMAIL,
            "token": token,
            "token_use": "session",
            "source": "external_idp",
            "iss": claims.get("iss"),
            "auth_provider": "provider-7857",
            "teams": list(self.teams),
            "is_admin": False,
        }


def _wire_external_identity(monkeypatch: pytest.MonkeyPatch, directory: _MutableTeamDirectory) -> str:
    """Wire the external-IDP path with the in-memory cache and return a bearer token."""
    monkeypatch.setattr(vc.settings, "sso_api_token_auth_enabled", True, raising=False)
    monkeypatch.setattr(vc.settings, "jwt_issuer", "mcpgateway", raising=False)
    monkeypatch.setattr(vc, "_has_trusted_providers", lambda db: True)
    monkeypatch.setattr(vc, "get_redis_client", AsyncMock(return_value=None))
    monkeypatch.setattr(vc, "verify_external_idp_token", AsyncMock(return_value=({"iss": ISSUER, "sub": "user-a", "exp": int(time.time()) + 3600}, MagicMock())))
    monkeypatch.setattr(vc, "build_external_identity", AsyncMock(side_effect=directory.build))
    return jwt.encode({"iss": ISSUER, "sub": "user-a", "exp": int(time.time()) + 3600}, "test-key", algorithm="HS256")


def _mock_team() -> MagicMock:
    team = MagicMock(spec=EmailTeam)
    team.id = TEAM_ID
    team.is_personal = False
    team.is_active = True
    return team


def _mock_membership() -> MagicMock:
    membership = MagicMock(spec=EmailTeamMember)
    membership.id = "membership-7857"
    membership.team_id = TEAM_ID
    membership.user_email = USER_EMAIL
    membership.role = "member"
    membership.is_active = True
    return membership


@pytest.fixture(autouse=True)
def _reset_external_identity_cache():
    """Start and finish each test from an empty in-memory identity cache."""
    vc._external_identity_cache.clear()
    yield
    vc._external_identity_cache.clear()


@pytest.mark.asyncio
async def test_remove_member_evicts_cached_external_identity(monkeypatch):
    """A removal must make the next resolution see the reduced team list, not the cached one."""
    directory = _MutableTeamDirectory(teams=[TEAM_ID])
    service = TeamManagementService(MagicMock())
    mock_team = _mock_team()
    membership = _mock_membership()

    token = _wire_external_identity(monkeypatch, directory)
    first = await vc._maybe_verify_external(token, None)
    assert first["teams"] == [TEAM_ID]
    assert directory.build_calls == 1

    # Second resolution is served from the cache: one build call total.
    cached = await vc._maybe_verify_external(token, None)
    assert cached["teams"] == [TEAM_ID]
    assert directory.build_calls == 1

    # Membership removal mutates the directory, then the service must evict the cache.
    directory.teams = []
    mock_db = MagicMock()
    mock_query = MagicMock()
    mock_query.filter.return_value.first.return_value = membership
    mock_db.query.return_value = mock_query
    service.db = mock_db
    service._role_service = MagicMock()
    service._role_service.get_role_by_name = AsyncMock(return_value=None)

    with patch.object(service, "get_team_by_id", return_value=mock_team):
        assert await service.remove_member_from_team(team_id=TEAM_ID, user_email=USER_EMAIL) is True
    await asyncio.sleep(0)

    refreshed = await vc._maybe_verify_external(token, None)
    assert refreshed["teams"] == []
    assert directory.build_calls == 2


@pytest.mark.asyncio
async def test_invalidate_external_identity_cache_evicts_redis_and_memory_entries(monkeypatch):
    """A targeted invalidation must delete matching Redis keys and in-memory entries."""

    class _FakeRedis:
        """Minimal async Redis surface used by the identity cache."""

        def __init__(self, data: dict[str, str]) -> None:
            self.data = data
            self.deleted: list[str] = []

        async def get(self, key: str):
            return self.data.get(key)

        async def delete(self, key: str) -> None:
            self.deleted.append(key)
            self.data.pop(key, None)

        async def scan_iter(self, match: str = "*"):
            prefix = match.rstrip("*")
            for key in list(self.data):
                if key.startswith(prefix):
                    yield key

        async def set(self, key: str, value: str, ex: int = 0) -> None:
            self.data[key] = value

    user_key = vc._EXTERNAL_IDENTITY_REDIS_PREFIX + vc._token_hash("user-token")
    other_key = vc._EXTERNAL_IDENTITY_REDIS_PREFIX + vc._token_hash("other-token")
    monkeypatch.setattr(vc.settings, "external_identity_cache_ttl", 60, raising=False)
    fake = _FakeRedis({})

    monkeypatch.setattr(vc, "get_redis_client", AsyncMock(return_value=fake))
    await vc._external_identity_cache_put(vc._token_hash("user-token"), {"email": USER_EMAIL, "teams": [TEAM_ID]}, None)
    await vc._external_identity_cache_put(vc._token_hash("other-token"), {"email": "other@example.com", "teams": [TEAM_ID]}, None)
    assert set(fake.data) == {user_key, other_key}

    await vc.invalidate_external_identity_cache(USER_EMAIL)
    assert fake.deleted == [user_key]
    assert set(fake.data) == {other_key}

    # In-memory fallback: only the matching user's entry goes.
    monkeypatch.setattr(vc, "get_redis_client", AsyncMock(return_value=None))
    await vc._external_identity_cache_put(vc._token_hash("user-token"), {"email": USER_EMAIL, "teams": [TEAM_ID]}, None)
    await vc._external_identity_cache_put(vc._token_hash("other-token"), {"email": "other@example.com", "teams": [TEAM_ID]}, None)
    assert len(vc._external_identity_cache) == 2

    await vc.invalidate_external_identity_cache([USER_EMAIL])
    assert list(vc._external_identity_cache) == [vc._token_hash("other-token")]


@pytest.mark.asyncio
async def test_delete_team_evicts_cached_external_identity_for_all_members(monkeypatch):
    """Deleting a team must evict the cached identity of every member in under one pass."""
    directory = _MutableTeamDirectory(teams=[TEAM_ID])
    service = TeamManagementService(MagicMock())
    mock_team = _mock_team()
    membership = _mock_membership()

    token = _wire_external_identity(monkeypatch, directory)
    first = await vc._maybe_verify_external(token, None)
    assert first["teams"] == [TEAM_ID]

    directory.teams = []
    mock_db = MagicMock()
    mock_query = MagicMock()
    mock_query.filter.return_value.all.return_value = [membership]
    mock_query.filter.return_value.update.return_value = None
    mock_db.query.return_value = mock_query
    service.db = mock_db

    with patch.object(service, "get_team_by_id", return_value=mock_team):
        assert await service.delete_team(team_id=TEAM_ID, deleted_by="admin@example.com") is True
    await asyncio.sleep(0)

    refreshed = await vc._maybe_verify_external(token, None)
    assert refreshed["teams"] == []
    assert directory.build_calls == 2
