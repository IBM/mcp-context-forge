# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_auth_helpers.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Targeted tests for auth helper functions.
"""

# Standard
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

# Third-Party
import pytest

# First-Party
import mcpgateway.auth as auth
from mcpgateway.db import EmailUser


class DummyResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def all(self):
        return self._value if isinstance(self._value, list) else []


class DummySession:
    def __init__(self, results=None):
        self._results = list(results or [])
        self.commit_called = False
        self.rollback_called = False
        self.invalidate_called = False
        self.close_called = False

    def execute(self, _query):
        value = self._results.pop(0) if self._results else None
        return DummyResult(value)

    def commit(self):
        self.commit_called = True

    def rollback(self):
        self.rollback_called = True

    def invalidate(self):
        self.invalidate_called = True

    def close(self):
        self.close_called = True


@contextmanager
def _session_ctx(session):
    yield session


def test_log_auth_event_builds_extra(monkeypatch):
    logger = SimpleNamespace(log=lambda *_args, **_kwargs: None)
    called = {}

    def _capture(level, message, extra=None):  # noqa: ARG001 - signature matches logger.log
        called["extra"] = extra

    logger.log = _capture
    monkeypatch.setattr(auth, "get_correlation_id", lambda: "req-1")

    auth._log_auth_event(logger, "msg", user_id="u1", auth_method="jwt", auth_success=True, security_event="authentication", security_severity="high")
    assert called["extra"]["request_id"] == "req-1"
    assert called["extra"]["user_id"] == "u1"
    assert called["extra"]["auth_method"] == "jwt"


def test_get_db_commit_and_close(monkeypatch):
    session = DummySession()
    monkeypatch.setattr(auth, "SessionLocal", lambda: session)

    gen = auth.get_db()
    _ = next(gen)
    with pytest.raises(StopIteration):
        gen.send(None)

    assert session.commit_called is True
    assert session.close_called is True


def test_get_db_rollback_invalidate(monkeypatch):
    class FailingSession(DummySession):
        def rollback(self):
            super().rollback()
            raise RuntimeError("rollback fail")

    session = FailingSession()
    monkeypatch.setattr(auth, "SessionLocal", lambda: session)

    gen = auth.get_db()
    _ = next(gen)
    with pytest.raises(RuntimeError):
        gen.throw(RuntimeError("boom"))

    assert session.rollback_called is True
    assert session.invalidate_called is True
    assert session.close_called is True


def test_get_personal_team_sync(monkeypatch):
    session = DummySession(results=[SimpleNamespace(id="team-1")])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    assert auth._get_personal_team_sync("user@example.com") == "team-1"


def test_get_user_team_ids_sync(monkeypatch):
    session = DummySession(results=[[("t1",), ("t2",)]])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    assert auth._get_user_team_ids_sync("user@example.com") == ["t1", "t2"]


@pytest.mark.asyncio
async def test_resolve_teams_from_db_async_admin_bypass():
    assert await auth._resolve_teams_from_db("user@example.com", {"is_admin": True}) is None


@pytest.mark.asyncio
async def test_resolve_teams_from_db_async_cache_hit(monkeypatch):
    dummy_cache = SimpleNamespace(
        get_user_teams=AsyncMock(return_value=["t1"]),
        set_user_teams=AsyncMock(),
    )

    # First-Party
    import mcpgateway.cache.auth_cache as auth_cache_mod

    monkeypatch.setattr(auth_cache_mod, "auth_cache", dummy_cache)
    assert await auth._resolve_teams_from_db("user@example.com", {"is_admin": False}) == ["t1"]
    dummy_cache.set_user_teams.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_teams_from_db_async_cache_miss_sets_cache(monkeypatch):
    dummy_cache = SimpleNamespace(
        get_user_teams=AsyncMock(return_value=None),
        set_user_teams=AsyncMock(),
    )

    # First-Party
    import mcpgateway.cache.auth_cache as auth_cache_mod

    monkeypatch.setattr(auth_cache_mod, "auth_cache", dummy_cache)
    monkeypatch.setattr(auth, "_get_user_team_ids_sync", lambda _email: ["t1"])

    async def fake_to_thread(fn, *args, **kwargs):  # noqa: ARG001
        return fn(*args, **kwargs)

    monkeypatch.setattr(auth.asyncio, "to_thread", fake_to_thread)

    assert await auth._resolve_teams_from_db("user@example.com", {"is_admin": False}) == ["t1"]
    dummy_cache.set_user_teams.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_team_from_token_variants(monkeypatch):
    # Teams with dict format
    assert await auth.get_team_from_token({"teams": [{"id": "t1"}], "sub": "user@example.com"}) == "t1"

    # Teams with string format
    assert await auth.get_team_from_token({"teams": ["t2"], "sub": "user@example.com"}) == "t2"

    # SECURITY: Empty teams list means public-only - NO fallback to personal team
    assert await auth.get_team_from_token({"teams": [], "sub": "user@example.com"}) is None

    # SECURITY: Missing teams claim also means public-only - NO fallback to personal team
    # This is the secure-first approach: missing teams = public-only everywhere
    assert await auth.get_team_from_token({"sub": "user@example.com"}) is None


def test_normalize_token_teams():
    """Test token teams normalization for consistent security checks."""
    # Missing teams key → public-only ([])
    assert auth.normalize_token_teams({"sub": "user@example.com"}) == []

    # Explicit empty teams → public-only ([])
    assert auth.normalize_token_teams({"sub": "user@example.com", "teams": []}) == []

    # Explicit null + non-admin → public-only ([])
    assert auth.normalize_token_teams({"sub": "user@example.com", "teams": None, "user": {"is_admin": False}}) == []

    # Explicit null + admin → admin bypass (None)
    assert auth.normalize_token_teams({"sub": "user@example.com", "teams": None, "user": {"is_admin": True}}) is None

    # Explicit null + missing user → public-only ([])
    assert auth.normalize_token_teams({"sub": "user@example.com", "teams": None}) == []

    # Teams with string values → normalized list
    assert auth.normalize_token_teams({"sub": "user@example.com", "teams": ["team1", "team2"]}) == ["team1", "team2"]

    # Teams with dict format → normalized to string IDs
    assert auth.normalize_token_teams({"sub": "user@example.com", "teams": [{"id": "team1"}]}) == ["team1"]

    # Teams with mixed format → normalized to string IDs
    assert auth.normalize_token_teams({"sub": "user@example.com", "teams": [{"id": "team1"}, "team2"]}) == ["team1", "team2"]

    # Top-level is_admin check (explicit null + top-level is_admin)
    assert auth.normalize_token_teams({"sub": "user@example.com", "teams": None, "is_admin": True}) is None


def test_check_token_revoked_sync(monkeypatch):
    session = DummySession(results=[SimpleNamespace(id="revoked")])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    assert auth._check_token_revoked_sync("jti") is True


def test_lookup_api_token_sync_expired(monkeypatch):
    expired_token = SimpleNamespace(
        expires_at=datetime.now(timezone.utc) - timedelta(days=1),
        jti="jti-1",
        user_email="user@example.com",
        last_used=None,
    )
    session = DummySession(results=[expired_token])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    assert auth._lookup_api_token_sync("hash") == {"expired": True}


def test_lookup_api_token_sync_expired_naive_datetime(monkeypatch):
    """Naive datetime from SQLite is correctly detected as expired."""
    expired_token = SimpleNamespace(
        expires_at=datetime(2026, 3, 8, 12, 0, 0),  # naive (no tzinfo)
        jti="jti-1",
        user_email="user@example.com",
        last_used=None,
    )
    session = DummySession(results=[expired_token])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    monkeypatch.setattr("mcpgateway.db.utc_now", lambda: datetime(2026, 3, 9, 12, 0, 0, tzinfo=timezone.utc))
    assert auth._lookup_api_token_sync("hash") == {"expired": True}


def test_lookup_api_token_sync_not_expired_naive_datetime(monkeypatch):
    """Naive datetime from SQLite in the future is correctly detected as not expired."""
    active_token = SimpleNamespace(
        expires_at=datetime(2026, 3, 10, 12, 0, 0),  # naive, in the future
        jti="jti-1",
        user_email="user@example.com",
        last_used=None,
        resource_scopes=["tools.read", "servers.use"],  # Added for scope enforcement
    )
    session = DummySession(results=[active_token, None])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    monkeypatch.setattr("mcpgateway.db.utc_now", lambda: datetime(2026, 3, 9, 12, 0, 0, tzinfo=timezone.utc))
    result = auth._lookup_api_token_sync("hash")
    assert result["user_email"] == "user@example.com"
    assert result["resource_scopes"] == ["tools.read", "servers.use"]


def test_lookup_api_token_sync_revoked(monkeypatch):
    api_token = SimpleNamespace(
        expires_at=None,
        jti="jti-1",
        user_email="user@example.com",
        last_used=None,
    )
    session = DummySession(results=[api_token, SimpleNamespace(id="revoked")])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    assert auth._lookup_api_token_sync("hash") == {"revoked": True}


def test_lookup_api_token_sync_active(monkeypatch):
    api_token = SimpleNamespace(
        expires_at=None,
        jti="jti-1",
        user_email="user@example.com",
        last_used=None,
        resource_scopes=["a2a.read", "tools.execute"],  # Added for scope enforcement
    )
    session = DummySession(results=[api_token, None])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    result = auth._lookup_api_token_sync("hash")
    assert result["user_email"] == "user@example.com"
    assert result["resource_scopes"] == ["a2a.read", "tools.execute"]
    assert session.commit_called is True


def test_is_api_token_jti_sync(monkeypatch):
    session = DummySession(results=[SimpleNamespace(id=1)])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    assert auth._is_api_token_jti_sync("jti") is True

    @contextmanager
    def _boom_session():
        raise RuntimeError("db fail")
        yield  # pragma: no cover

    monkeypatch.setattr(auth, "fresh_db_session", _boom_session)
    assert auth._is_api_token_jti_sync("jti") is True


def test_get_user_by_email_sync(monkeypatch):
    user = SimpleNamespace(
        email="user@example.com",
        password_hash="hash",
        full_name="User",
        is_admin=False,
        is_active=True,
        email_verified_at=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        auth_provider="local",
        password_hash_type="argon2id",
        password_change_required=False,
        password_changed_at=None,
    )
    session = DummySession(results=[user])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    result = auth._get_user_by_email_sync("user@example.com")
    assert isinstance(result, EmailUser)
    assert result.email == "user@example.com"
    assert result.password_hash == "hash"
    assert result.password_hash_type == "argon2id"


def test_get_auth_context_batched_sync(monkeypatch):
    user = SimpleNamespace(
        email="user@example.com",
        password_hash="hash",
        full_name="User",
        is_admin=True,
        is_active=True,
        email_verified_at=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        auth_provider="local",
        password_hash_type="argon2id",
        password_change_required=False,
    )
    team = SimpleNamespace(id="team-1")
    # Results in query execution order: user, personal_team, team_ids (.all()), revocation
    session = DummySession(results=[user, team, [("team-1",)], SimpleNamespace(id="revoked")])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    result = auth._get_auth_context_batched_sync("user@example.com", "jti-1")
    assert result["user"]["email"] == "user@example.com"
    assert result["user"]["password_hash"] == "hash"
    assert result["user"]["password_hash_type"] == "argon2id"
    assert result["personal_team_id"] == "team-1"
    assert result["team_ids"] == ["team-1"]
    assert result["is_token_revoked"] is True

    session = DummySession(results=[None])
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    result = auth._get_auth_context_batched_sync("missing@example.com")
    assert result["user"] is None


def test_session_predates_password_change():
    changed = datetime(2026, 1, 1, 12, 0, 5, tzinfo=timezone.utc)
    changed_ts = int(changed.timestamp())
    session = {"token_use": "session", "iat": changed_ts - 1}

    assert auth.session_predates_password_change(session, changed) is True
    assert auth.session_predates_password_change(session, changed.replace(tzinfo=None)) is True  # SQLite returns naive datetimes
    assert auth.session_predates_password_change({**session, "iat": changed_ts}, changed) is False  # same second stays valid
    assert auth.session_predates_password_change({**session, "token_use": "api"}, changed) is False
    assert auth.session_predates_password_change({"token_use": "session"}, changed) is False
    assert auth.session_predates_password_change(session, None) is False


def test_session_predates_password_change_respects_setting(monkeypatch):
    monkeypatch.setattr(auth.settings, "password_reset_invalidate_sessions", False)
    changed = datetime(2026, 1, 1, 12, 0, 5, tzinfo=timezone.utc)
    assert auth.session_predates_password_change({"token_use": "session", "iat": 1}, changed) is False


def test_get_auth_context_batched_sync_revokes_stale_session(monkeypatch):
    changed = datetime(2026, 1, 1, 12, 0, 5, tzinfo=timezone.utc)
    user = SimpleNamespace(
        email="user@example.com",
        password_hash="hash",
        full_name="User",
        is_admin=False,
        is_active=True,
        email_verified_at=None,
        created_at=changed,
        updated_at=changed,
        auth_provider="local",
        password_hash_type="argon2id",
        password_change_required=False,
        password_changed_at=changed,
    )
    changed_ts = int(changed.timestamp())

    def _run(iat):
        session = DummySession(results=[user, None, [], None])  # user, personal team, memberships, no revocation row
        monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
        return auth._get_auth_context_batched_sync("user@example.com", "jti-1", {"token_use": "session", "iat": iat})

    assert _run(changed_ts - 1)["is_token_revoked"] is True
    assert _run(changed_ts)["is_token_revoked"] is False


@pytest.fixture
def token_db(monkeypatch):
    """In-memory database holding the tables the auth helpers read."""
    # Third-Party
    import sqlalchemy as sa
    from sqlalchemy.orm import sessionmaker

    # First-Party
    from mcpgateway.db import EmailApiToken, EmailTeam, EmailTeamMember, TokenRevocation

    engine = sa.create_engine("sqlite://")
    for model in (EmailUser, EmailTeam, EmailTeamMember, EmailApiToken, TokenRevocation):
        model.__table__.create(engine)
    session = sessionmaker(bind=engine)()
    monkeypatch.setattr(auth, "fresh_db_session", lambda: _session_ctx(session))
    yield session
    session.close()
    engine.dispose()


def _api_token(jti, is_active):
    # First-Party
    from mcpgateway.db import EmailApiToken

    return EmailApiToken(id=f"id-{jti}", user_email="user@example.com", name=f"name-{jti}", jti=jti, token_hash=f"hash-{jti}", is_active=is_active)


def test_check_token_revoked_sync_treats_deactivated_api_token_as_revoked(token_db):
    """A token deactivated before revocation rows were written is still rejected."""
    token_db.add_all([_api_token("legacy-inactive", False), _api_token("active", True)])
    token_db.commit()

    assert auth._check_token_revoked_sync("legacy-inactive") is True
    assert auth._check_token_revoked_sync("active") is False
    assert auth._check_token_revoked_sync("unknown-jti") is False


def test_check_token_revoked_sync_honours_revocation_row(token_db):
    """A revocation row rejects the token even though it is still active."""
    # First-Party
    from mcpgateway.db import TokenRevocation

    token_db.add(_api_token("revoked", True))
    token_db.add(TokenRevocation(jti="revoked", revoked_by="admin@example.com", reason="test"))
    token_db.commit()

    assert auth._check_token_revoked_sync("revoked") is True


def test_get_auth_context_batched_sync_flags_deactivated_api_token(token_db):
    """The batched query reports a deactivated API token as revoked."""
    token_db.add_all([_api_token("legacy-inactive", False), _api_token("active", True)])
    token_db.commit()

    assert auth._get_auth_context_batched_sync("missing@example.com", "legacy-inactive")["is_token_revoked"] is True
    assert auth._get_auth_context_batched_sync("missing@example.com", "active")["is_token_revoked"] is False
