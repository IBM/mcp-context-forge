# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_session_affinity.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for SessionAffinity (cluster-affinity layer for #4205).
After the #4205 refactor hollowed the pool-era machinery, ``SessionAffinity``
is the Redis-backed ownership + routing layer that keeps a downstream MCP
session pinned to one worker. No per-worker upstream-session state lives here
anymore — ``UpstreamSessionRegistry`` owns that. These tests focus on the
pure helpers, the Redis-mocked state machine, and the lifecycle hooks.
"""

# Future
from __future__ import annotations

# Standard
import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import pytest


@pytest.fixture(autouse=True)
def _reset_affinity_singleton():
    """Clear the global singleton around every test so state doesn't leak."""
    # First-Party
    import mcpgateway.services.session_affinity as sa

    sa._mcp_session_pool = None
    yield
    sa._mcp_session_pool = None


def _sign_forward(request: dict) -> dict:
    """Attach a valid ``forward_sig`` over the whole forwarded envelope.

    The consumers now verify the entire envelope (identity + operation +
    response_channel), not just the auth context, so tests that exercise the happy
    path build the same signature the publishers (``forward_to_owner`` /
    ``forward_request_to_owner``) would. Must be called after the payload is fully
    built: any field mutated afterwards invalidates the signature.
    """
    # First-Party
    from mcpgateway.auth_context import FORWARD_SIG_FIELD, sign_redis_forward_envelope  # pylint: disable=import-outside-toplevel

    if request.get("auth_context") is None:
        # Envelopes that don't set a context get a placeholder so the consumer's
        # required-auth-context check passes on the happy path.
        request["auth_context"] = "ctx"
    request[FORWARD_SIG_FIELD] = sign_redis_forward_envelope(request)
    return request


class _FakeRedis:
    """Minimal mock for the redis asyncio client surface SessionAffinity uses.

    Stores keys in an in-memory dict, supports SET NX/EX, GET, DELETE,
    EXISTS, SETEX, EXPIRE, EVAL (the Lua CAS script), PUBSUB publish, and
    SCAN. Not a full redis emulator — the goal is test coverage, not
    semantic equivalence with real redis.
    """

    def __init__(self):
        self.store: dict[str, bytes] = {}
        self.published: list[tuple[str, bytes]] = []
        self.eval_calls: list[tuple[str, tuple, tuple]] = []
        self.fail_next_set = False

    async def set(self, key, value, nx=False, ex=None):
        if self.fail_next_set:
            self.fail_next_set = False
            raise RuntimeError("simulated redis failure")
        if nx and key in self.store:
            return None
        self.store[key] = value.encode() if isinstance(value, str) else value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0

    async def exists(self, key):
        return 1 if key in self.store else 0

    async def setex(self, key, seconds, value):  # pylint: disable=unused-argument
        self.store[key] = value.encode() if isinstance(value, str) else value
        return True

    async def expire(self, key, seconds):  # pylint: disable=unused-argument
        return 1 if key in self.store else 0

    async def eval(self, script, numkeys, *args):  # pylint: disable=unused-argument
        # Emulate the two Lua CAS scripts SessionAffinity uses. Disambiguate by arg count.
        self.eval_calls.append((script, args[:numkeys], args[numkeys:]))
        key = args[0]

        if len(args) == 3:
            # register_session_owner(worker_id, ttl):
            #   * key missing         → fresh claim, return 1
            #   * cur matches worker  → refresh, return 2
            #   * cur is other worker → no-op, return 0
            worker_id = args[1]
            cur = self.store.get(key)
            if cur is None:
                self.store[key] = worker_id.encode() if isinstance(worker_id, str) else worker_id
                return 1
            cur_str = cur.decode() if isinstance(cur, bytes) else cur
            return 2 if cur_str == worker_id else 0

        if len(args) == 4:
            # Dead-worker reclaim CAS(expected_old, new_owner, ttl):
            #   * cur matches expected_old → overwrite with new_owner, return 1
            #   * anything else            → no-op, return 0
            expected_old = args[1]
            new_owner = args[2]
            cur = self.store.get(key)
            if cur is None:
                return 0
            cur_str = cur.decode() if isinstance(cur, bytes) else cur
            if cur_str == expected_old:
                self.store[key] = new_owner.encode() if isinstance(new_owner, str) else new_owner
                return 1
            return 0

        raise AssertionError(f"unexpected Lua script arity: {len(args)}")

    async def publish(self, channel, message):
        self.published.append((channel, message))
        return 1

    async def scan_iter(self, match=None, count=100):  # pylint: disable=unused-argument
        for key in list(self.store.keys()):
            if match is None or self._glob_match(match, key):
                yield key

    @staticmethod
    def _glob_match(pattern, key):
        # Minimal glob: only ``*`` wildcard, sufficient for scan prefixes used here.
        # Standard
        import fnmatch as _fn

        return _fn.fnmatch(key, pattern)


# ---------------------------------------------------------------------------
# Pure helpers — no Redis, no lifecycle state
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "session_id,expected",
    [
        ("downstream-abc-123", True),
        ("ABC_DEF_ghi-0", True),
        ("a" * 128, True),
        ("a" * 129, False),  # too long
        ("", False),  # empty
        ("has space", False),
        ("has/slash", False),
        ("has:colon", False),
    ],
)
def test_is_valid_mcp_session_id(session_id, expected):
    """Session id validator: the strict charset + 128-char limit protects Redis keys."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    assert SessionAffinity.is_valid_mcp_session_id(session_id) is expected


def test_sanitize_redis_key_component_replaces_problematic_chars():
    """Characters outside [a-zA-Z0-9_-] become underscores; empty input stays empty."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    assert affinity._sanitize_redis_key_component("") == ""  # pylint: disable=protected-access
    assert affinity._sanitize_redis_key_component("abc123") == "abc123"  # pylint: disable=protected-access
    assert affinity._sanitize_redis_key_component("abc/def:ghi jkl") == "abc_def_ghi_jkl"  # pylint: disable=protected-access
    # Underscores and hyphens are preserved.
    assert affinity._sanitize_redis_key_component("abc-def_ghi") == "abc-def_ghi"  # pylint: disable=protected-access


def test_session_mapping_redis_key_includes_hash_and_sanitised_id():
    """Mapping key shape: ``mcpgw:session_mapping:<sid>:<url-hash-16>:<transport>:<gateway>``."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    key = affinity._session_mapping_redis_key("sess-1", "https://u.example.com/mcp", "streamablehttp", "gw-1")  # pylint: disable=protected-access
    assert key.startswith("mcpgw:session_mapping:sess-1:")
    # url hash is 16 hex chars
    parts = key.split(":")
    assert len(parts[3]) == 16
    assert parts[-2] == "streamablehttp"
    assert parts[-1] == "gw-1"


def test_session_owner_key_has_expected_prefix():
    """Session-owner key is a simple ``mcpgw:pool_owner:<sid>`` prefix."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    assert SessionAffinity._session_owner_key("sess-1") == "mcpgw:pool_owner:sess-1"  # pylint: disable=protected-access


def test_worker_heartbeat_key_uses_module_worker_id():
    """Heartbeat key embeds the process-wide get_worker_id() constant (hostname+pid)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity, get_worker_id

    affinity = SessionAffinity()
    assert affinity._worker_heartbeat_key() == f"mcpgw:worker_heartbeat:{get_worker_id()}"  # pylint: disable=protected-access


# ---------------------------------------------------------------------------
# Module-level singleton accessors
# ---------------------------------------------------------------------------


def test_get_session_affinity_raises_when_not_initialised():
    """Calling the accessor before init raises RuntimeError with a clear message."""
    # First-Party
    from mcpgateway.services.session_affinity import get_session_affinity

    with pytest.raises(RuntimeError, match="not initialized"):
        get_session_affinity()


def test_init_session_affinity_sets_singleton_accessible_via_get():
    """Init sets the module singleton so get_session_affinity returns it.

    Calling init twice replaces the singleton with a fresh instance — the
    accessor ends up pointing at the second one. This matches main.py's
    lifecycle assumption that init runs exactly once at startup.
    """
    # First-Party
    from mcpgateway.services.session_affinity import get_session_affinity, init_session_affinity

    first = init_session_affinity(enable_notifications=False)
    assert get_session_affinity() is first
    second = init_session_affinity(enable_notifications=False)
    # Second init produces a fresh instance; get returns the newest.
    assert get_session_affinity() is second
    assert second is not first


@pytest.mark.asyncio
async def test_close_session_affinity_clears_singleton():
    """After close, accessor raises again; init produces a fresh instance."""
    # First-Party
    from mcpgateway.services.session_affinity import close_session_affinity, get_session_affinity, init_session_affinity

    first = init_session_affinity(enable_notifications=False)
    await close_session_affinity()
    with pytest.raises(RuntimeError, match="not initialized"):
        get_session_affinity()

    second = init_session_affinity(enable_notifications=False)
    assert second is not first


@pytest.mark.asyncio
async def test_drain_session_affinity_noop_when_singleton_absent():
    """drain_session_affinity must tolerate the uninitialised case silently."""
    # First-Party
    from mcpgateway.services.session_affinity import drain_session_affinity

    # No init before → delegates to nothing, returns cleanly.
    await drain_session_affinity()


@pytest.mark.asyncio
async def test_drain_session_affinity_delegates_to_drain_all():
    """When a singleton exists, drain_session_affinity forwards to its drain_all."""
    # First-Party
    from mcpgateway.services.session_affinity import drain_session_affinity, init_session_affinity

    affinity = init_session_affinity(enable_notifications=False)
    affinity.drain_all = AsyncMock()  # type: ignore[method-assign]
    await drain_session_affinity()
    affinity.drain_all.assert_awaited_once()


# ---------------------------------------------------------------------------
# Class lifecycle: __init__, close_all, drain_all
# ---------------------------------------------------------------------------


def test_session_affinity_init_default_metrics_zeroed():
    """Fresh instance has all metrics at zero and no background tasks."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    assert affinity._session_affinity_local_hits == 0  # pylint: disable=protected-access
    assert affinity._session_affinity_redis_hits == 0  # pylint: disable=protected-access
    assert affinity._session_affinity_misses == 0  # pylint: disable=protected-access
    assert affinity._forwarded_requests == 0  # pylint: disable=protected-access
    assert affinity._forwarded_request_failures == 0  # pylint: disable=protected-access
    assert affinity._forwarded_request_timeouts == 0  # pylint: disable=protected-access
    assert affinity._rpc_listener_task is None  # pylint: disable=protected-access
    assert affinity._heartbeat_task is None  # pylint: disable=protected-access
    assert affinity._closed is False  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_close_all_cancels_running_background_tasks(caplog):
    """close_all cancels heartbeat and RPC listener tasks and sets _closed."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _never():
        await asyncio.Event().wait()  # hangs forever until cancelled

    affinity._heartbeat_task = asyncio.create_task(_never(), name="fake-heartbeat")  # pylint: disable=protected-access
    affinity._rpc_listener_task = asyncio.create_task(_never(), name="fake-rpc")  # pylint: disable=protected-access

    with caplog.at_level("INFO", logger="mcpgateway.services.session_affinity"):
        await affinity.close_all()

    assert affinity._closed is True  # pylint: disable=protected-access
    assert affinity._heartbeat_task is None  # pylint: disable=protected-access
    assert affinity._rpc_listener_task is None  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_drain_all_is_logging_only_noop(caplog):
    """drain_all has no worker-local state to clear; it's a logged no-op that keeps the service live."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with caplog.at_level("INFO", logger="mcpgateway.services.session_affinity"):
        await affinity.drain_all()
    assert any("no worker-local state" in rec.getMessage() for rec in caplog.records)
    # Service remains operational.
    assert affinity._closed is False  # pylint: disable=protected-access


# ---------------------------------------------------------------------------
# register_session_mapping — Redis-backed ownership claim
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_session_mapping_short_circuits_when_feature_disabled():
    """If the global feature flag is off, register_session_mapping is a no-op (no Redis touched)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = False
        await affinity.register_session_mapping("sess-1", "http://u", "gw-1", "streamablehttp", "user@example.com")

    assert fake.store == {}


@pytest.mark.asyncio
async def test_register_session_mapping_rejects_invalid_session_id(caplog):
    """An invalid session id emits a WARNING and doesn't touch Redis."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
        caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_session_affinity_ttl = 300
        await affinity.register_session_mapping("bad/session/id", "http://u", "gw-1", "streamablehttp", "user@example.com")

    assert fake.store == {}
    assert any("Invalid mcp_session_id" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_register_session_mapping_happy_path_writes_mapping_and_claims_ownership():
    """A fresh valid session id stores the mapping JSON and claims ownership with SET NX."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity, get_worker_id

    affinity = SessionAffinity()
    fake = _FakeRedis()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_session_affinity_ttl = 300
        await affinity.register_session_mapping("sess-1", "http://u.example/mcp", "gw-1", "streamablehttp", "user@example.com")

    # Mapping + owner key exist in the fake.
    mapping_keys = [k for k in fake.store if k.startswith("mcpgw:session_mapping:")]
    owner_keys = [k for k in fake.store if k.startswith("mcpgw:pool_owner:")]
    assert mapping_keys
    assert owner_keys == ["mcpgw:pool_owner:sess-1"]
    # Ownership value is this worker id.
    assert fake.store["mcpgw:pool_owner:sess-1"].decode() == get_worker_id()


@pytest.mark.asyncio
async def test_register_session_mapping_anonymous_user_hashes_to_literal_anonymous():
    """When no user_email is provided, user_identity is "anonymous" literal (not a hash)."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_session_affinity_ttl = 300
        await affinity.register_session_mapping("sess-1", "http://u.example/mcp", "gw-1", "streamablehttp", None)

    mapping_key = next(k for k in fake.store if k.startswith("mcpgw:session_mapping:"))
    payload = orjson.loads(fake.store[mapping_key])
    assert payload["user_hash"] == "anonymous"


@pytest.mark.asyncio
async def test_register_session_mapping_tolerates_redis_failure(caplog):
    """Redis exceptions during mapping registration are logged at debug and swallowed."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _raises():
        raise RuntimeError("redis down")

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", side_effect=_raises),
        caplog.at_level("DEBUG", logger="mcpgateway.services.session_affinity"),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_session_affinity_ttl = 300
        await affinity.register_session_mapping("sess-1", "http://u", "gw-1", "streamablehttp", "user@example.com")

    assert any("Failed to store session mapping in Redis" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# register_session_owner — Lua CAS claim-or-refresh
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_session_owner_noop_when_feature_disabled():
    """Feature flag off → no Redis write."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = False
        await affinity.register_session_owner("sess-1")
    assert fake.eval_calls == []


@pytest.mark.asyncio
async def test_register_session_owner_fresh_claim_sets_key():
    """A previously-unclaimed session id becomes owned by this worker (Lua CAS returns 1)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity, get_worker_id

    affinity = SessionAffinity()
    fake = _FakeRedis()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_session_affinity_ttl = 300
        await affinity.register_session_owner("sess-1")

    assert fake.store.get("mcpgw:pool_owner:sess-1").decode() == get_worker_id()


@pytest.mark.asyncio
async def test_register_session_owner_refresh_when_same_worker():
    """If this worker already owns the session, Lua CAS refreshes TTL (returns 2) — still a no-op to the caller."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity, get_worker_id

    affinity = SessionAffinity()
    fake = _FakeRedis()
    fake.store["mcpgw:pool_owner:sess-1"] = get_worker_id().encode()

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_session_affinity_ttl = 300
        await affinity.register_session_owner("sess-1")

    # Key still exists, still owned by this worker (no poison).
    assert fake.store["mcpgw:pool_owner:sess-1"].decode() == get_worker_id()


@pytest.mark.asyncio
async def test_register_session_owner_yields_to_existing_other_worker():
    """When another worker owns the session, Lua CAS returns 0 — we must not overwrite."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    fake.store["mcpgw:pool_owner:sess-1"] = b"other-worker:12345"

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_session_affinity_ttl = 300
        await affinity.register_session_owner("sess-1")

    # Other worker's ownership preserved.
    assert fake.store["mcpgw:pool_owner:sess-1"] == b"other-worker:12345"


# ---------------------------------------------------------------------------
# _get_session_owner / get_session_owner (public wrapper)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_session_owner_returns_stored_worker_id():
    """Reads the owner worker id from the Redis key."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    fake.store["mcpgw:pool_owner:sess-1"] = b"worker-42"

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        owner = await affinity.get_session_owner("sess-1")
    assert owner == "worker-42"


@pytest.mark.asyncio
async def test_get_session_owner_returns_none_for_unclaimed():
    """Unclaimed session id → None."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        owner = await affinity.get_session_owner("never-seen")
    assert owner is None


@pytest.mark.asyncio
async def test_get_session_owner_none_when_feature_disabled():
    """Feature flag off → always returns None (no Redis)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with patch("mcpgateway.services.session_affinity.settings") as mock_settings:
        mock_settings.mcpgateway_session_affinity_enabled = False
        assert await affinity.get_session_owner("sess-1") is None


@pytest.mark.asyncio
async def test_get_session_owner_rejects_invalid_session_id():
    """Invalid session id short-circuits to None."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with patch("mcpgateway.services.session_affinity.settings") as mock_settings:
        mock_settings.mcpgateway_session_affinity_enabled = True
        assert await affinity.get_session_owner("has space") is None


# ---------------------------------------------------------------------------
# cleanup_session_owner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cleanup_session_owner_rejects_invalid_session_id(caplog):
    """Invalid input short-circuits with a debug log (no Redis call)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with (
        patch("mcpgateway.utils.redis_client.get_redis_client", new_callable=AsyncMock) as mock_get_redis,
        caplog.at_level("DEBUG", logger="mcpgateway.services.session_affinity"),
    ):
        await affinity.cleanup_session_owner("bad/id")
    mock_get_redis.assert_not_awaited()
    assert any("Invalid mcp_session_id for owner cleanup" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_cleanup_session_owner_only_deletes_keys_this_worker_owns():
    """Don't delete another worker's claim — only our own."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity, get_worker_id

    affinity = SessionAffinity()
    fake = _FakeRedis()
    fake.store["mcpgw:pool_owner:ours"] = get_worker_id().encode()
    fake.store["mcpgw:pool_owner:theirs"] = b"other-worker:5555"

    with patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)):
        await affinity.cleanup_session_owner("ours")
        await affinity.cleanup_session_owner("theirs")

    # Our key got deleted, theirs is preserved.
    assert "mcpgw:pool_owner:ours" not in fake.store
    assert fake.store["mcpgw:pool_owner:theirs"] == b"other-worker:5555"


@pytest.mark.asyncio
async def test_cleanup_session_owner_tolerates_redis_failure(caplog):
    """Redis errors during cleanup are swallowed at debug level."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _raises():
        raise RuntimeError("cleanup redis error")

    with (
        patch("mcpgateway.utils.redis_client.get_redis_client", side_effect=_raises),
        caplog.at_level("DEBUG", logger="mcpgateway.services.session_affinity"),
    ):
        await affinity.cleanup_session_owner("sess-1")
    assert any("Failed to cleanup session owner" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# start_heartbeat — background task scheduling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_heartbeat_noop_when_feature_disabled():
    """Feature flag off → no task scheduled."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with patch("mcpgateway.services.session_affinity.settings") as mock_settings:
        mock_settings.mcpgateway_session_affinity_enabled = False
        affinity.start_heartbeat()
    assert affinity._heartbeat_task is None  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_start_heartbeat_schedules_task_once():
    """Calling twice doesn't stack two tasks; the second call is a no-op while the first is still running."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with patch("mcpgateway.services.session_affinity.settings") as mock_settings:
        mock_settings.mcpgateway_session_affinity_enabled = True
        affinity.start_heartbeat()
        first_task = affinity._heartbeat_task  # pylint: disable=protected-access
        affinity.start_heartbeat()
        second_task = affinity._heartbeat_task  # pylint: disable=protected-access

    assert first_task is second_task
    # Clean up: cancel so pytest doesn't complain about hanging tasks.
    first_task.cancel()
    try:
        await first_task
    except asyncio.CancelledError:
        pass


# ---------------------------------------------------------------------------
# _is_worker_alive
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_is_worker_alive_returns_true_when_heartbeat_key_exists():
    """If the heartbeat key is present in Redis, the worker is considered alive."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    fake.store["mcpgw:worker_heartbeat:worker-xyz"] = b"alive"

    with patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)):
        assert await affinity._is_worker_alive("worker-xyz") is True  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_is_worker_alive_returns_false_when_heartbeat_absent():
    """Missing heartbeat key → treat worker as dead."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    with patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)):
        assert await affinity._is_worker_alive("ghost-worker") is False  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_is_worker_alive_fails_open_on_redis_error():
    """Redis unavailable → assume alive (don't reclaim sessions on network hiccups)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _raises():
        raise RuntimeError("redis error")

    with patch("mcpgateway.utils.redis_client.get_redis_client", side_effect=_raises):
        assert await affinity._is_worker_alive("worker-xyz") is True  # pylint: disable=protected-access


# ---------------------------------------------------------------------------
# forward_request_to_owner — cross-worker RPC routing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_forward_request_to_owner_noop_when_feature_disabled():
    """Feature off → None (caller executes locally)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with patch("mcpgateway.services.session_affinity.settings") as mock_settings:
        mock_settings.mcpgateway_session_affinity_enabled = False
        assert await affinity.forward_request_to_owner("sess-1", {"method": "tools/list"}, "ctx") is None


@pytest.mark.asyncio
async def test_forward_request_to_owner_invalid_session_id_returns_none():
    """Invalid session id → None short-circuit."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with patch("mcpgateway.services.session_affinity.settings") as mock_settings:
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        assert await affinity.forward_request_to_owner("bad id", {"method": "x"}, "ctx") is None


@pytest.mark.asyncio
async def test_forward_request_to_owner_none_when_redis_unavailable():
    """No Redis → None (caller executes locally)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=None)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        assert await affinity.forward_request_to_owner("sess-1", {"method": "x"}, "ctx") is None


@pytest.mark.asyncio
async def test_forward_request_to_owner_no_owner_returns_none():
    """Unclaimed session → None (caller treats as new session, claims locally)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        assert await affinity.forward_request_to_owner("sess-1", {"method": "tools/list"}, "ctx") is None


@pytest.mark.asyncio
async def test_forward_request_to_owner_returns_none_when_we_own_the_session():
    """Self-owned session → None (caller executes locally, no forwarding needed)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity, get_worker_id

    affinity = SessionAffinity()
    fake = _FakeRedis()
    fake.store["mcpgw:pool_owner:sess-1"] = get_worker_id().encode()

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        assert await affinity.forward_request_to_owner("sess-1", {"method": "tools/list"}, "ctx") is None


@pytest.mark.asyncio
async def test_forward_request_to_owner_swallows_unexpected_errors_as_none():
    """An unexpected error during forwarding increments the failure counter and returns None."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _raises():
        raise RuntimeError("unexpected redis kaboom")

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", side_effect=_raises),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        assert await affinity.forward_request_to_owner("sess-1", {"method": "tools/list"}, "ctx") is None
    assert affinity._forwarded_request_failures == 1  # pylint: disable=protected-access


# ---------------------------------------------------------------------------
# Heartbeat loop (drive one iteration, then exit)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_heartbeat_loop_writes_key_then_exits_on_close():
    """A single iteration writes the heartbeat key via SETEX; closing the service ends the loop."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()

    # Patch sleep to unblock the loop instantly, and close the service after first iteration.
    iterations = {"n": 0}
    original_sleep = asyncio.sleep

    async def _fast_sleep(_seconds):
        iterations["n"] += 1
        affinity._closed = True  # pylint: disable=protected-access
        await original_sleep(0)

    with (
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
        patch("mcpgateway.services.session_affinity.asyncio.sleep", _fast_sleep),
    ):
        await affinity._run_heartbeat_loop()  # pylint: disable=protected-access

    assert iterations["n"] == 1
    # Heartbeat key was written.
    assert affinity._worker_heartbeat_key() in fake.store  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_run_heartbeat_loop_swallows_redis_errors_and_keeps_going():
    """A Redis error in the loop is logged at debug and doesn't stop the heartbeat."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    calls = {"n": 0}

    async def _sometimes_raises():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("redis blip")
        return _FakeRedis()

    original_sleep = asyncio.sleep

    async def _stop_after_two(_seconds):
        if calls["n"] >= 2:
            affinity._closed = True  # pylint: disable=protected-access
        await original_sleep(0)

    with (
        patch("mcpgateway.utils.redis_client.get_redis_client", side_effect=_sometimes_raises),
        patch("mcpgateway.services.session_affinity.asyncio.sleep", _stop_after_two),
    ):
        await affinity._run_heartbeat_loop()  # pylint: disable=protected-access

    # Two iterations: one with an error, one without.
    assert calls["n"] >= 2


# ---------------------------------------------------------------------------
# Notification integration helpers — tolerate missing notification service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_affinity_notification_service_tolerates_missing_notification_service():
    """When the notification service can't be reached, this helper logs and returns cleanly."""
    # First-Party
    from mcpgateway.services.session_affinity import start_affinity_notification_service

    with patch("mcpgateway.services.notification_service.get_notification_service", side_effect=RuntimeError("not configured")):
        await start_affinity_notification_service(gateway_service=None)  # should not raise


def test_register_gateway_capabilities_for_notifications_tolerates_missing_service():
    """Early-boot races where notification service isn't up yet: swallow the RuntimeError."""
    # First-Party
    from mcpgateway.services.session_affinity import register_gateway_capabilities_for_notifications

    with patch("mcpgateway.services.notification_service.get_notification_service", side_effect=RuntimeError("not initialised")):
        # Should not raise.
        register_gateway_capabilities_for_notifications("gw-1", {"tools": {"listChanged": True}})


def test_unregister_gateway_from_notifications_tolerates_missing_service():
    """Mirror of the register helper — no notification service → silent no-op."""
    # First-Party
    from mcpgateway.services.session_affinity import unregister_gateway_from_notifications

    with patch("mcpgateway.services.notification_service.get_notification_service", side_effect=RuntimeError("not initialised")):
        unregister_gateway_from_notifications("gw-1")


def test_register_gateway_capabilities_for_notifications_forwards_to_service_when_available():
    """When the notification service is up, this helper forwards the capabilities through to it."""
    # First-Party
    from mcpgateway.services.session_affinity import register_gateway_capabilities_for_notifications

    mock_svc = MagicMock()
    with patch("mcpgateway.services.notification_service.get_notification_service", return_value=mock_svc):
        register_gateway_capabilities_for_notifications("gw-1", {"tools": {"listChanged": True}})
    mock_svc.register_gateway_capabilities.assert_called_once_with("gw-1", {"tools": {"listChanged": True}})


def test_unregister_gateway_from_notifications_forwards_to_service_when_available():
    """Mirror of the register forwarding test."""
    # First-Party
    from mcpgateway.services.session_affinity import unregister_gateway_from_notifications

    mock_svc = MagicMock()
    with patch("mcpgateway.services.notification_service.get_notification_service", return_value=mock_svc):
        unregister_gateway_from_notifications("gw-1")
    mock_svc.unregister_gateway.assert_called_once_with("gw-1")


# ---------------------------------------------------------------------------
# forward_to_owner — HTTP transport pub/sub forwarding
# ---------------------------------------------------------------------------


class _FakePubSub:
    """Minimal pubsub mock returning one fake message then yielding nothing (simulates timeout)."""

    def __init__(self, response_payload: bytes | None = None):
        self._response = response_payload
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        return False

    async def subscribe(self, *channels):
        self.subscribed.extend(channels)

    async def unsubscribe(self, *channels):
        self.unsubscribed.extend(channels)

    async def close(self):
        self.closed = True

    async def get_message(self, ignore_subscribe_messages=True, timeout=0.1):  # pylint: disable=unused-argument
        if self._response is not None:
            msg = {"type": "message", "data": self._response}
            self._response = None
            return msg
        # No more messages — mimic timeout poll.
        await asyncio.sleep(0)
        return None

    async def listen(self):
        if self._response is not None:
            yield {"type": "message", "data": self._response}
            self._response = None


class _FakeRedisWithPubSub(_FakeRedis):
    """FakeRedis that returns controllable pubsub instances (one per call)."""

    def __init__(self, response_payload: bytes | None = None):
        super().__init__()
        self._response_payload = response_payload
        self.last_pubsub: _FakePubSub | None = None

    def pubsub(self):
        self.last_pubsub = _FakePubSub(self._response_payload)
        return self.last_pubsub


@pytest.mark.asyncio
async def test_forward_to_owner_noop_when_feature_disabled():
    """Feature off → None from HTTP-forward path too."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with patch("mcpgateway.services.session_affinity.settings") as mock_settings:
        mock_settings.mcpgateway_session_affinity_enabled = False
        result = await affinity.forward_to_owner("other-worker", "sess-1", "POST", "/mcp", {}, b"", auth_context="ctx")
    assert result is None


@pytest.mark.asyncio
async def test_forward_to_owner_invalid_session_id_returns_none():
    """Invalid session id → None."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with patch("mcpgateway.services.session_affinity.settings") as mock_settings:
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity.forward_to_owner("w-1", "bad id", "POST", "/mcp", {}, b"", auth_context="ctx")
    assert result is None


def _forward_error(result: dict) -> dict:
    """Decode the JSON-RPC error body of a terminal HTTP-forward failure response."""
    # Third-Party
    import orjson

    assert result is not None
    assert result["headers"] == {"content-type": "application/json"}
    return orjson.loads(result["body"])


@pytest.mark.asyncio
async def test_forward_to_owner_returns_retry_safe_error_when_redis_unavailable():
    """No Redis → terminal 503 that echoes the request id and is safe to retry (nothing was published)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=None)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity.forward_to_owner("w-1", "sess-1", "POST", "/mcp", {}, b'{"jsonrpc":"2.0","id":"req-9","method":"tools/call"}', auth_context="ctx")
    assert result["status"] == 503
    payload = _forward_error(result)
    assert payload["id"] == "req-9"
    assert payload["error"]["code"] == -32603
    assert payload["error"]["data"] == {"reason": "redis_unavailable", "retry_safe": True}
    assert affinity._forwarded_request_failures == 1  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_forward_to_owner_decodes_hex_body_from_response():
    """Happy path: fake pubsub yields one message; the hex-encoded body is decoded back to bytes."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    # Upstream response: status=200, body=b"hello" (encoded as hex in the JSON envelope).
    response = orjson.dumps({"status": 200, "headers": {"Content-Type": "application/json"}, "body": b"hello".hex()})
    fake = _FakeRedisWithPubSub(response_payload=response)

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity.forward_to_owner("other-worker", "sess-1", "POST", "/mcp", {"h": "v"}, b"req-body", auth_context="ctx")

    assert result is not None
    assert result["status"] == 200
    assert result["body"] == b"hello"
    # Published to the owner's HTTP channel.
    assert any(chan == "mcpgw:pool_http:other-worker" for chan, _ in fake.published)
    # Forward metrics bumped.
    assert affinity._forwarded_requests == 1  # pylint: disable=protected-access
    assert fake.last_pubsub.closed is True, "PubSub was not closed"


@pytest.mark.asyncio
async def test_forward_to_owner_includes_auth_context_in_redis_payload():
    """The encoded auth context from the originating worker is carried in the forwarded Redis payload.

    Without this, the owner worker cannot reconstruct the StreamableHTTP user
    that ``streamable_http_auth()`` already validated at the edge, so forwarded
    OAuth and ``MCP_REQUIRE_AUTH=false`` requests would re-authenticate against
    the public ``/rpc`` and fail with 401.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    # Make the pubsub wait return immediately so we focus on the published payload.
    fake = _FakeRedisWithPubSub(response_payload=orjson.dumps({"status": 200, "headers": {}, "body": b"".hex()}))

    encoded_ctx = "base64url-encoded-auth-ctx-from-edge"
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity.forward_to_owner(
            owner_worker_id="other-worker",
            mcp_session_id="sess-auth",
            method="POST",
            path="/servers/srv-9/mcp",
            headers={"Authorization": "Bearer x"},
            body=b'{"jsonrpc":"2.0","method":"tools/list","id":1}',
            auth_context=encoded_ctx,
        )

    # Locate the forward payload published to the owner's HTTP channel.
    owner_channels = [(chan, payload) for chan, payload in fake.published if chan == "mcpgw:pool_http:other-worker"]
    assert owner_channels, "forward payload was not published to the owner channel"
    forward_data = orjson.loads(owner_channels[0][1])
    assert forward_data["type"] == "http_forward"
    assert forward_data["auth_context"] == encoded_ctx


@pytest.mark.asyncio
async def test_forward_to_owner_refuses_to_publish_without_auth_context():
    """Sender side: a missing/empty auth_context is refused before publishing.

    The Redis http_forward hop must always carry a signed auth context, so
    forward_to_owner returns a 403 (and publishes nothing) when handed an empty
    context, rather than emitting an unsigned payload the consumer would reject.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedisWithPubSub(response_payload=orjson.dumps({"status": 200, "headers": {}, "body": b"".hex()}))

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity.forward_to_owner("other-worker", "sess-no-ctx", "POST", "/mcp", {}, b"", auth_context="")

    # Refused with a 403, and nothing was published to Redis.
    assert result is not None and result["status"] == 403
    assert fake.published == []
    assert affinity._forwarded_request_failures == 1  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_public_only_forward_signs_and_consumer_accepts():
    """Public-only path: publisher encodes a non-empty context and signs it; consumer verifies and dispatches (no integrity 403).

    Directly disproves the ``auth_context=None for public-only`` premise: a permissive-mode
    (``is_authenticated`` False) context still encodes non-empty, is signed on the Redis hop,
    and is accepted by the owner-side consumer, which dispatches to ``/_internal/mcp/rpc``.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.auth_context import encode_internal_mcp_auth_context
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    sid = "sess-public-rt"
    encoded = encode_internal_mcp_auth_context({"email": None, "teams": [], "is_authenticated": False})
    assert encoded  # public-only context is non-empty once encoded
    jsonrpc_body = orjson.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})

    # Publisher side: sign + publish.
    pub_fake = _FakeRedisWithPubSub(response_payload=orjson.dumps({"status": 200, "headers": {}, "body": b"".hex()}))
    with (
        patch("mcpgateway.services.session_affinity.settings") as ms,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=pub_fake)),
    ):
        ms.mcpgateway_session_affinity_enabled = True
        ms.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity.forward_to_owner("other-worker", sid, "POST", "/mcp", {}, jsonrpc_body, auth_context=encoded)

    forward_data = orjson.loads(pub_fake.published[0][1])
    assert forward_data["auth_context"] == encoded  # non-empty context forwarded
    assert forward_data["forward_sig"]  # and the whole envelope is signed

    # Consumer side: verify + dispatch (mocked internal endpoint).
    consumer_fake = _FakeRedis()
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, text_body="ok"))
    with (
        patch("mcpgateway.services.session_affinity.settings") as ms2,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        ms2.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(forward_data, consumer_fake)  # pylint: disable=protected-access

    # Accepted and dispatched to the trusted-internal endpoint, NOT an integrity 403.
    assert client.last_post_kwargs is not None
    assert client.last_post_kwargs["auth_context"] == encoded  # trusted dispatch carries the edge context
    assert orjson.loads(consumer_fake.published[0][1])["status"] != 403


@pytest.mark.asyncio
async def test_forward_to_owner_times_out_with_correlated_not_retry_safe_error():
    """No reply after publish → metric incremented, terminal 504 with the request id, not retry-safe."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedisWithPubSub(response_payload=None)  # no response ever

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 0.05  # short timeout
        result = await affinity.forward_to_owner("other-worker", "sess-1", "POST", "/mcp", {}, b'{"jsonrpc":"2.0","id":42,"method":"tools/call"}', auth_context="ctx")

    assert result["status"] == 504
    payload = _forward_error(result)
    assert payload["id"] == 42
    assert payload["error"]["data"] == {"reason": "owner_timeout", "retry_safe": False}
    assert "Session not found" not in payload["error"]["message"]
    assert len(fake.published) == 1  # the owner may have received the request
    assert affinity._forwarded_request_timeouts == 1  # pylint: disable=protected-access
    assert fake.last_pubsub.closed is True, "PubSub was not closed"


# ---------------------------------------------------------------------------
# start_rpc_listener — early-exit when Redis unavailable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_rpc_listener_returns_when_feature_disabled():
    """Feature off → listener doesn't start (no Redis touched)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", new_callable=AsyncMock) as mock_get_redis,
    ):
        mock_settings.mcpgateway_session_affinity_enabled = False
        await affinity.start_rpc_listener()
    mock_get_redis.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_rpc_listener_returns_cleanly_when_redis_unavailable(caplog):
    """No Redis → log at debug and return (don't retry forever in a tight loop)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=None)),
        caplog.at_level("DEBUG", logger="mcpgateway.services.session_affinity"),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        await affinity.start_rpc_listener()
    assert any("RPC listener not started" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# Additional branches: _is_worker_alive / register_session_owner / _get_session_owner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_is_worker_alive_returns_true_when_redis_is_none():
    """If get_redis_client returns None (no Redis configured), fail open — treat as alive."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=None)):
        assert await affinity._is_worker_alive("worker-xyz") is True  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_register_session_owner_debug_logs_on_invalid_session_id(caplog):
    """Invalid session id short-circuits with a DEBUG log (no Redis touched)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", new_callable=AsyncMock) as mock_get_redis,
        caplog.at_level("DEBUG", logger="mcpgateway.services.session_affinity"),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        await affinity.register_session_owner("bad/id")
    mock_get_redis.assert_not_awaited()
    assert any("Invalid mcp_session_id for owner registration" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_register_session_owner_tolerates_redis_error(caplog):
    """Redis failure during ownership claim → logged at debug, returns cleanly."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _raises():
        raise RuntimeError("eval failed")

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", side_effect=_raises),
        caplog.at_level("DEBUG", logger="mcpgateway.services.session_affinity"),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_session_affinity_ttl = 300
        await affinity.register_session_owner("sess-1")
    assert any("Failed to register session owner in Redis" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_get_session_owner_tolerates_redis_error():
    """An exception reading the owner key → logged + returns None (caller executes locally)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _raises():
        raise RuntimeError("redis fetch failed")

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", side_effect=_raises),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        assert await affinity.get_session_owner("sess-1") is None


@pytest.mark.asyncio
async def test_register_session_mapping_logs_existing_owner_when_set_nx_returns_none():
    """When SET NX fails because another worker already owns the key, log the existing owner at debug."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    # Pre-populate: another worker already owns this session.
    fake.store["mcpgw:pool_owner:sess-1"] = b"worker-other"

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_session_affinity_ttl = 300
        await affinity.register_session_mapping("sess-1", "http://u", "gw-1", "streamablehttp", "user@example.com")

    # Other worker's ownership preserved (SET NX didn't overwrite).
    assert fake.store["mcpgw:pool_owner:sess-1"] == b"worker-other"


# ---------------------------------------------------------------------------
# forward_request_to_owner — happy path via mocked pubsub + timeout
# ---------------------------------------------------------------------------


class _FakePubSubListenStream:
    """Async-iterable pubsub stand-in for the ``async for msg in pubsub.listen()`` loop."""

    def __init__(self, response_: bytes | None):
        self._response = response_
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def subscribe(self, *channels):
        self.subscribed.extend(channels)

    async def unsubscribe(self, *channels):
        self.unsubscribed.extend(channels)

    async def close(self):
        self.closed = True

    def listen(self):
        payload = self._response
        self._response = None

        async def _gen():
            if payload is None:
                # Hang so the outer `async with asyncio.timeout(...)` fires.
                await asyncio.Event().wait()
                return
            yield {"type": "message", "data": payload}

        return _gen()


class _FakeRedisWithListen(_FakeRedis):
    """Fake Redis whose pubsub() yields a listen-streaming mock."""

    def __init__(self, response_payload: bytes | None = None):
        super().__init__()
        self._response_payload = response_payload
        self.last_pubsub: _FakePubSubListenStream | None = None

    def pubsub(self):
        self.last_pubsub = _FakePubSubListenStream(self._response_payload)
        return self.last_pubsub


@pytest.mark.asyncio
async def test_forward_request_to_owner_happy_path_via_pubsub():
    """Happy path: other worker owns session, we forward via pub/sub and receive the response."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    # Pre-populate: session is owned by a DIFFERENT worker (so we forward, not execute locally).
    # Worker heartbeat present (so _is_worker_alive returns True).
    fake = _FakeRedisWithListen(response_payload=orjson.dumps({"jsonrpc": "2.0", "result": {"ok": True}, "id": 1}))
    fake.store["mcpgw:pool_owner:sess-1"] = b"other-worker"
    fake.store["mcpgw:worker_heartbeat:other-worker"] = b"alive"

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        mock_settings.mcpgateway_session_affinity_ttl = 300
        result = await affinity.forward_request_to_owner("sess-1", {"method": "tools/list"}, "ctx")

    assert result == {"jsonrpc": "2.0", "result": {"ok": True}, "id": 1}
    assert affinity._forwarded_requests == 1  # pylint: disable=protected-access
    # Check that the request was published on the owner's RPC channel.
    assert any(chan == "mcpgw:pool_rpc:other-worker" for chan, _ in fake.published)


@pytest.mark.asyncio
async def test_forward_request_to_owner_envelope_carries_fresh_timestamp():
    """The rpc_forward envelope sets ``timestamp`` so the owner-side stale-envelope drop is live.

    Without it, ``_dispatch_forwarded``'s age check is a no-op for the RPC/SSE path
    and burst back-log accumulates work the requester has already timed out on.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.auth_context import verify_redis_forward_envelope
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedisWithListen(response_payload=orjson.dumps({"jsonrpc": "2.0", "result": {"ok": True}, "id": 1}))
    fake.store["mcpgw:pool_owner:sess-1"] = b"other-worker"
    fake.store["mcpgw:worker_heartbeat:other-worker"] = b"alive"

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        mock_settings.mcpgateway_session_affinity_ttl = 300
        before = time.time()
        await affinity.forward_request_to_owner("sess-1", {"method": "tools/list"}, "ctx")
        after = time.time()

    forward_data = orjson.loads(fake.published[0][1])
    assert before <= forward_data["timestamp"] <= after
    # The timestamp is inside the signed envelope, so the signature still verifies.
    assert verify_redis_forward_envelope(forward_data)


@pytest.mark.asyncio
async def test_forward_request_to_owner_preserves_edge_traceparent_over_stale_ambient():
    """An edge-injected traceparent survives even when the ambient OTel context is a stale span.

    SDK handler tasks inherit the context of whichever request spawned the session
    task, so the ambient span there may belong to a different (earlier) request.
    The forwarded envelope's trace ID must match the inbound request's, not the
    ambient one.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    edge_traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    stale_traceparent = "00-00000000000000000000000000deadc0-00f067aa0ba902b7-01"

    def _stale_inject(carrier):
        carrier["traceparent"] = stale_traceparent

    affinity = SessionAffinity()
    fake = _FakeRedisWithListen(response_payload=orjson.dumps({"jsonrpc": "2.0", "result": {"ok": True}, "id": 1}))
    fake.store["mcpgw:pool_owner:sess-1"] = b"other-worker"
    fake.store["mcpgw:worker_heartbeat:other-worker"] = b"alive"

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
        patch("mcpgateway.observability.otel_context_active", return_value=True),
        patch("mcpgateway.observability.otel_inject", side_effect=_stale_inject),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        mock_settings.mcpgateway_session_affinity_ttl = 300
        await affinity.forward_request_to_owner(
            "sess-1",
            {"method": "tools/call", "headers": {"traceparent": edge_traceparent}},
            "ctx",
        )

    forward_data = orjson.loads(fake.published[0][1])
    assert forward_data["headers"]["traceparent"] == edge_traceparent


@pytest.mark.asyncio
async def test_forward_request_to_owner_injects_ambient_trace_context_when_headers_lack_it():
    """Without an edge traceparent, the hop falls back to injecting the ambient context."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    ambient_traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

    def _ambient_inject(carrier):
        carrier["traceparent"] = ambient_traceparent

    affinity = SessionAffinity()
    fake = _FakeRedisWithListen(response_payload=orjson.dumps({"jsonrpc": "2.0", "result": {"ok": True}, "id": 1}))
    fake.store["mcpgw:pool_owner:sess-1"] = b"other-worker"
    fake.store["mcpgw:worker_heartbeat:other-worker"] = b"alive"

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
        patch("mcpgateway.observability.otel_context_active", return_value=True),
        patch("mcpgateway.observability.otel_inject", side_effect=_ambient_inject),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        mock_settings.mcpgateway_session_affinity_ttl = 300
        await affinity.forward_request_to_owner("sess-1", {"method": "tools/list", "headers": {}}, "ctx")

    forward_data = orjson.loads(fake.published[0][1])
    assert forward_data["headers"]["traceparent"] == ambient_traceparent


@pytest.mark.asyncio
async def test_forward_request_to_owner_raises_and_counts_timeout_when_no_response():
    """No response from owner within timeout → metric bumped, asyncio.TimeoutError propagates."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedisWithListen(response_payload=None)  # listen hangs forever
    fake.store["mcpgw:pool_owner:sess-1"] = b"other-worker"
    fake.store["mcpgw:worker_heartbeat:other-worker"] = b"alive"

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 0.05  # short
        mock_settings.mcpgateway_session_affinity_ttl = 300
        with pytest.raises(asyncio.TimeoutError):
            await affinity.forward_request_to_owner("sess-1", {"method": "tools/list"}, "ctx")

    assert affinity._forwarded_request_timeouts == 1  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_forward_request_to_owner_reclaims_session_from_dead_worker():
    """Dead owner worker → Lua CAS reclaims ownership to us; caller executes locally (None)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity, get_worker_id

    affinity = SessionAffinity()
    fake = _FakeRedis()
    # Dead owner (no heartbeat key).
    fake.store["mcpgw:pool_owner:sess-1"] = b"dead-worker"

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        mock_settings.mcpgateway_session_affinity_ttl = 300
        result = await affinity.forward_request_to_owner("sess-1", {"method": "tools/list"}, "ctx")

    # We reclaimed + now own it → execute locally (None).
    assert result is None
    # Ownership was transferred to us.
    assert fake.store["mcpgw:pool_owner:sess-1"].decode() == get_worker_id()


# ---------------------------------------------------------------------------
# _execute_forwarded_request — internal HTTP call
# ---------------------------------------------------------------------------


class _FakeHttpResponse:
    """Minimal httpx.Response stand-in."""

    def __init__(self, status_code: int, json_body: Any = None, text_body: str = ""):
        self.status_code = status_code
        self._json = json_body
        self.text = text_body
        self.content = (text_body or "").encode()
        self.headers: dict[str, str] = {}

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self):
        if self._json is None:
            raise ValueError("no JSON body")
        return self._json


class _FakeHttpxClient:
    """Async-CM httpx.AsyncClient stand-in with controllable responses."""

    def __init__(self, response: _FakeHttpResponse | None = None, raise_exc: Exception | None = None):
        self._response = response
        self._raise_exc = raise_exc
        self.last_post_kwargs: dict | None = None
        self.last_request_kwargs: dict | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def post(self, url, *, json=None, content=None, headers=None, timeout=None):
        self.last_post_kwargs = {"url": url, "json": json, "content": content, "headers": headers, "timeout": timeout}
        if self._raise_exc is not None:
            raise self._raise_exc
        return self._response

    async def request(self, *, method, url, headers=None, content=None, timeout=None):
        self.last_request_kwargs = {"method": method, "url": url, "headers": headers, "content": content, "timeout": timeout}
        if self._raise_exc is not None:
            raise self._raise_exc
        return self._response

    async def as_post_rpc(self, *, content=None, headers=None, timeout=None, auth_context=None):
        """Adapter so this fake can stand in for ``utils.internal_http.post_rpc_in_process``.

        Patching the helper to this method lets the fake capture
        ``content``/``headers``/``timeout``/``auth_context`` for the call-site assertions.
        """
        self.last_post_kwargs = {"content": content, "headers": headers, "timeout": timeout, "auth_context": auth_context}
        if self._raise_exc is not None:
            raise self._raise_exc
        return self._response


@pytest.mark.asyncio
async def test_execute_forwarded_request_success_returns_result():
    """200-OK JSON-RPC response → the result is unwrapped and returned."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, json_body={"jsonrpc": "2.0", "result": {"tools": []}, "id": 1}))

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity._execute_forwarded_request(  # pylint: disable=protected-access
            _sign_forward({"method": "tools/list", "params": {}, "headers": {"Authorization": "Bearer x"}, "req_id": 1, "mcp_session_id": "sess-12345678"})
        )

    assert result == {"result": {"tools": []}}
    # x-forwarded-internally header is added to prevent loops.
    assert client.last_post_kwargs["headers"].get("x-forwarded-internally") == "true"  # type: ignore[index]
    # The verified edge context is passed through to the trusted-internal dispatch.
    assert client.last_post_kwargs["auth_context"]  # type: ignore[index]


@pytest.mark.asyncio
async def test_execute_forwarded_request_carries_trace_context_headers():
    """traceparent/tracestate from the envelope ride the internal dispatch past the passthrough allowlist."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, json_body={"jsonrpc": "2.0", "result": {}, "id": 1}))
    trace_headers = {
        "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        "tracestate": "congo=t61rcWkgMzE",
    }

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity._execute_forwarded_request(  # pylint: disable=protected-access
            _sign_forward({"method": "tools/list", "params": {}, "headers": trace_headers, "req_id": 1, "mcp_session_id": "sess-trace"})
        )

    assert result == {"result": {}}
    assert client.last_post_kwargs["headers"]["traceparent"] == trace_headers["traceparent"]  # type: ignore[index]
    assert client.last_post_kwargs["headers"]["tracestate"] == trace_headers["tracestate"]  # type: ignore[index]


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_carries_trace_context_headers():
    """traceparent/tracestate from an http_forward envelope are carried explicitly past the passthrough allowlist."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "id": 1})
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, text_body='{"jsonrpc":"2.0","result":{},"id":1}'))
    trace_headers = {
        "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        "tracestate": "congo=t61rcWkgMzE",
    }

    class _Redis:
        def __init__(self):
            self.published: list[tuple[str, bytes]] = []

        async def publish(self, channel, payload):
            self.published.append((channel, payload))
            return 1

    redis = _Redis()
    envelope = _sign_forward(
        {
            "type": "http_forward",
            "response_channel": "resp-trace",
            "method": "POST",
            "path": "/mcp",
            "headers": trace_headers,
            "body": body.hex(),
            "mcp_session_id": "sess-trace",
            "req_id": 1,
        }
    )

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(envelope, redis)  # pylint: disable=protected-access

    assert client.last_post_kwargs["headers"]["traceparent"] == trace_headers["traceparent"]  # type: ignore[index]
    assert client.last_post_kwargs["headers"]["tracestate"] == trace_headers["tracestate"]  # type: ignore[index]
    assert redis.published and redis.published[0][0] == "resp-trace"


@pytest.mark.asyncio
async def test_execute_forwarded_request_rejects_forged_signature():
    """An rpc forward with an invalid envelope signature is rejected, never dispatched."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, json_body={"jsonrpc": "2.0", "result": {}, "id": 1}))
    request = {
        "method": "tools/list",
        "params": {},
        "headers": {},
        "req_id": 1,
        "mcp_session_id": "sess-forged",
        "auth_context": "forged-admin-ctx",
        "forward_sig": "deadbeef" * 8,  # not a valid envelope HMAC
    }
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity._execute_forwarded_request(request)  # pylint: disable=protected-access

    assert result["error"]["code"] == -32003  # integrity rejection
    assert client.last_post_kwargs is None  # never dispatched


@pytest.mark.asyncio
async def test_execute_forwarded_request_rejects_missing_signature():
    """An rpc forward with no auth context / signature is rejected, never dispatched (fail closed)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, json_body={"jsonrpc": "2.0", "result": {}, "id": 1}))
    request = {"method": "tools/list", "params": {}, "headers": {}, "req_id": 1, "mcp_session_id": "sess-nosig"}
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity._execute_forwarded_request(request)  # pylint: disable=protected-access

    assert result["error"]["code"] == -32003
    assert client.last_post_kwargs is None


@pytest.mark.asyncio
async def test_execute_forwarded_request_propagates_jsonrpc_error_in_response():
    """A JSON-RPC error in the response body is propagated verbatim."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    error_body = {"jsonrpc": "2.0", "error": {"code": -32603, "message": "internal"}, "id": 1}
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, json_body=error_body))

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity._execute_forwarded_request(  # pylint: disable=protected-access
            _sign_forward({"method": "tools/call", "params": {"name": "x"}, "headers": {}, "req_id": 1, "mcp_session_id": "sess-abcd"})
        )

    assert result == {"error": {"code": -32603, "message": "internal"}}


@pytest.mark.asyncio
async def test_execute_forwarded_request_maps_non_2xx_http_to_jsonrpc_error():
    """HTTP 500 with a plain error body → wrapped as a JSON-RPC error code -32603."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    client = _FakeHttpxClient(response=_FakeHttpResponse(500, json_body={"detail": "database down"}, text_body=""))

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity._execute_forwarded_request(_sign_forward({"method": "tools/list", "params": {}, "headers": {}, "req_id": 1, "mcp_session_id": "s"}))  # pylint: disable=protected-access

    assert "error" in result
    assert result["error"]["code"] == -32603
    assert "HTTP 500" in result["error"]["message"]
    assert "database down" in result["error"]["message"]


@pytest.mark.asyncio
async def test_execute_forwarded_request_timeout_returns_timeout_error():
    """httpx TimeoutException → JSON-RPC timeout error envelope."""
    # Third-Party
    import httpx

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    client = _FakeHttpxClient(raise_exc=httpx.TimeoutException("timed out"))

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity._execute_forwarded_request(_sign_forward({"method": "tools/list", "params": {}, "headers": {}, "req_id": 1, "mcp_session_id": "s"}))  # pylint: disable=protected-access

    assert result == {"error": {"code": -32603, "message": "Internal request timeout"}}


@pytest.mark.asyncio
async def test_execute_forwarded_request_generic_error_returns_wrapped_error():
    """Any other exception is wrapped as a JSON-RPC error (code -32603, message=str(exc))."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    client = _FakeHttpxClient(raise_exc=RuntimeError("boom"))

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity._execute_forwarded_request(_sign_forward({"method": "tools/list", "params": {}, "headers": {}, "req_id": 1, "mcp_session_id": "s"}))  # pylint: disable=protected-access

    assert result == {"error": {"code": -32603, "message": "boom"}}


# ---------------------------------------------------------------------------
# _execute_forwarded_http_request — HTTP transport fanout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_publishes_response_via_redis():
    """Happy path: dispatch in-process to the trusted internal endpoint and publish the response back."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    response = _FakeHttpResponse(200, text_body="response-body")
    response.headers = {"content-type": "application/json"}
    client = _FakeHttpxClient(response=response)

    jsonrpc_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    request = {
        "response_channel": "mcpgw:pool_http_response:req-1",
        "method": "POST",
        "path": "/servers/srv-9/mcp",
        "query_string": "",
        "headers": {"Authorization": "Bearer x"},
        "body": jsonrpc_body.hex(),
        "original_worker": "origin-worker",
        "mcp_session_id": "sess-123456789",
        "auth_context": "encoded-ctx",
    }
    _sign_forward(request)

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(request, fake)  # pylint: disable=protected-access

    # Dispatched via the trusted-internal helper (which attaches the trust headers), NOT the public /rpc.
    assert client.last_post_kwargs is not None
    assert client.last_post_kwargs["auth_context"] == "encoded-ctx"
    headers = client.last_post_kwargs["headers"]
    assert headers["x-mcp-session-id"] == "sess-123456789"
    # server_id from the path is injected into JSON-RPC params before dispatch.
    sent_body = orjson.loads(client.last_post_kwargs["content"])
    assert sent_body["params"]["server_id"] == "srv-9"

    # Response published to the requester's channel.
    assert fake.published
    chan, payload = fake.published[0]
    assert chan == "mcpgw:pool_http_response:req-1"
    decoded = orjson.loads(payload)
    assert decoded["status"] == 200
    assert bytes.fromhex(decoded["body"]) == b"response-body"


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_publishes_500_error_on_exception():
    """If the internal HTTP call raises, a 500 error envelope is still published to Redis."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    client = _FakeHttpxClient(raise_exc=RuntimeError("internal crash"))

    jsonrpc_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    request = {
        "response_channel": "mcpgw:pool_http_response:req-2",
        "method": "POST",
        "path": "/mcp",
        "headers": {},
        "body": jsonrpc_body.hex(),
        "mcp_session_id": "sess-abcdef",
        "auth_context": "ctx-err",
    }
    _sign_forward(request)

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(request, fake)  # pylint: disable=protected-access

    # Error response still published so the requester doesn't hang.
    chan, payload = fake.published[0]
    assert chan == "mcpgw:pool_http_response:req-2"
    decoded = orjson.loads(payload)
    assert decoded["status"] == 500


# ---------------------------------------------------------------------------
# init_session_affinity — notification-handler factory path
# ---------------------------------------------------------------------------


def test_init_session_affinity_with_notifications_enabled_wires_handler_factory():
    """When enable_notifications=True and no factory is provided, a handler factory is built from the notification service."""
    # First-Party
    from mcpgateway.services.session_affinity import init_session_affinity

    mock_notif_svc = MagicMock()
    mock_notif_svc.create_message_handler = MagicMock(return_value=lambda msg: None)

    with patch("mcpgateway.services.notification_service.init_notification_service", return_value=mock_notif_svc) as mock_init:
        affinity = init_session_affinity(enable_notifications=True, notification_debounce_seconds=5.0)

    mock_init.assert_called_once_with(debounce_seconds=5.0)
    # Exercising the handler factory exposes it to coverage on
    # `default_handler_factory` closure.
    assert affinity._message_handler_factory is not None  # pylint: disable=protected-access
    affinity._message_handler_factory("http://u", "gw-1", downstream_session_id="sess-test")  # pylint: disable=protected-access
    mock_notif_svc.create_message_handler.assert_called_once()


@pytest.mark.asyncio
async def test_close_session_affinity_also_closes_notification_service_when_present():
    """close_session_affinity forwards to close_notification_service if it imports cleanly."""
    # First-Party
    from mcpgateway.services.session_affinity import close_session_affinity, init_session_affinity

    init_session_affinity(enable_notifications=False)

    mock_close = AsyncMock()
    with patch("mcpgateway.services.notification_service.close_notification_service", mock_close):
        await close_session_affinity()
    mock_close.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_affinity_notification_service_initialises_with_gateway_when_service_present():
    """When the notification service is up, start_affinity_notification_service wires the gateway through."""
    # First-Party
    from mcpgateway.services.session_affinity import start_affinity_notification_service

    mock_notif_svc = MagicMock()
    mock_notif_svc.initialize = AsyncMock()
    gateway_svc = MagicMock()

    with patch("mcpgateway.services.notification_service.get_notification_service", return_value=mock_notif_svc):
        await start_affinity_notification_service(gateway_service=gateway_svc)

    mock_notif_svc.initialize.assert_awaited_once_with(gateway_svc)


# ---------------------------------------------------------------------------
# start_rpc_listener main loop — dispatch messages to executors
# ---------------------------------------------------------------------------


class _ListenerPubSub:
    """Pubsub stand-in with a controllable get_message() sequence for listener tests."""

    def __init__(self, messages: list[dict | None]):
        self._messages = list(messages)
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()
        return False

    async def subscribe(self, *channels):
        self.subscribed.extend(channels)

    async def unsubscribe(self, *channels):
        self.unsubscribed.extend(channels)

    async def close(self):
        self.closed = True

    async def get_message(self, ignore_subscribe_messages=True, timeout=1.0):  # pylint: disable=unused-argument
        if self._messages:
            return self._messages.pop(0)
        # Signal the outer loop to exit by returning a terminator marker; the
        # test flips `_closed` after consuming the real messages.
        await asyncio.sleep(0)
        return None


@pytest.mark.asyncio
async def test_start_rpc_listener_dispatches_rpc_forward_and_http_forward_messages():
    """Happy path: listener receives one rpc_forward + one http_forward, dispatches each, then exits."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    # Craft two incoming messages — one of each forward type — plus a terminator
    # that flips _closed so the while-loop exits after dispatch.
    rpc_req = orjson.dumps({"type": "rpc_forward", "response_channel": "resp-rpc", "method": "tools/list", "req_id": 1})
    http_req = orjson.dumps({"type": "http_forward", "response_channel": "resp-http", "method": "POST", "path": "/mcp", "headers": {}, "body": "", "mcp_session_id": "sess-1"})

    messages = [
        {"type": "message", "data": rpc_req},
        {"type": "message", "data": http_req},
    ]
    pubsub = _ListenerPubSub(messages)

    class _FakeListenerRedis:
        def __init__(self):
            self.published: list[tuple[str, bytes]] = []

        def pubsub(self):
            return pubsub

        async def publish(self, channel, payload):
            self.published.append((channel, payload))
            return 1

    redis = _FakeListenerRedis()

    # Stop the listener after both forwarded-dispatches have been called.
    dispatched: list[str] = []

    async def _record_rpc(request):
        dispatched.append("rpc")
        if "rpc" in dispatched and "http" in dispatched:
            affinity._closed = True  # pylint: disable=protected-access
        return {"result": "ok"}

    async def _record_http(request, _redis):
        dispatched.append("http")
        if "rpc" in dispatched and "http" in dispatched:
            affinity._closed = True  # pylint: disable=protected-access

    affinity._execute_forwarded_request = _record_rpc  # type: ignore[method-assign]
    affinity._execute_forwarded_http_request = _record_http  # type: ignore[method-assign]

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=redis)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_affinity_forward_concurrency = 8
        mock_settings.mcpgateway_affinity_session_lock_timeout = 5
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 30
        # Bound the test in case of any hang.
        await asyncio.wait_for(affinity.start_rpc_listener(), timeout=3.0)

    # Dispatches run as concurrent tasks now — let them finish before asserting.
    if affinity._forward_tasks:  # pylint: disable=protected-access
        await asyncio.wait_for(asyncio.gather(*affinity._forward_tasks, return_exceptions=True), timeout=3.0)

    assert set(dispatched) == {"rpc", "http"}
    # The RPC response was published back on the caller's channel.
    assert any(c == "resp-rpc" for c, _ in redis.published)


@pytest.mark.asyncio
async def test_start_rpc_listener_tolerates_unknown_forward_type(caplog):
    """An unknown `type` field gets a WARNING and the loop continues (doesn't kill the listener)."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    messages = [
        {"type": "message", "data": orjson.dumps({"type": "mystery_forward", "response_channel": "resp-x"})},
    ]
    pubsub = _ListenerPubSub(messages)

    class _StopAfterOne:
        def __init__(self):
            self.seen = 0

        def pubsub(self):
            return pubsub

        async def publish(self, _channel, _payload):  # pragma: no cover — should not be called
            return 0

    redis = _StopAfterOne()

    # Schedule the listener to close after processing the mystery message.
    original_get = pubsub.get_message

    async def _stop_after_get(*args, **kwargs):
        msg = await original_get(*args, **kwargs)
        if msg is None:
            affinity._closed = True  # pylint: disable=protected-access
        return msg

    pubsub.get_message = _stop_after_get  # type: ignore[assignment]

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=redis)),
        caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_affinity_forward_concurrency = 8
        await asyncio.wait_for(affinity.start_rpc_listener(), timeout=3.0)

    assert any("Unknown forward type" in rec.getMessage() for rec in caplog.records if rec.levelname == "WARNING")


@pytest.mark.asyncio
async def test_start_rpc_listener_swallows_exception_in_message_loop(caplog):
    """If an iteration raises (e.g. bad JSON), the listener logs a warning and keeps going."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    messages = [
        {"type": "message", "data": b"not-json-at-all"},  # orjson.loads will raise
    ]
    pubsub = _ListenerPubSub(messages)

    class _FakeRedisStop:
        def pubsub(self):
            return pubsub

        async def publish(self, *_a, **_k):  # pragma: no cover
            return 0

    redis = _FakeRedisStop()

    original_get = pubsub.get_message

    async def _stop_after_bad(*args, **kwargs):
        msg = await original_get(*args, **kwargs)
        if msg is None:
            affinity._closed = True  # pylint: disable=protected-access
        return msg

    pubsub.get_message = _stop_after_bad  # type: ignore[assignment]

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=redis)),
        caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_affinity_forward_concurrency = 8
        await asyncio.wait_for(affinity.start_rpc_listener(), timeout=3.0)

    assert any("Error processing forwarded request" in rec.getMessage() for rec in caplog.records if rec.levelname == "WARNING")


# ---------------------------------------------------------------------------
# Per-session forward ordering (listener dispatch locks)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_forwarded_serializes_same_session_and_parallelizes_sessions():
    """Same-session forwards never overlap; different sessions may run concurrently."""
    # Third-Party
    import asyncio

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    affinity._forward_semaphore = asyncio.Semaphore(8)  # pylint: disable=protected-access

    current: dict[str, int] = {}
    max_overlap: dict[str, int] = {}
    completed: list[str] = []

    class _RedisSink:
        async def publish(self, *_a, **_k):
            return 1

    async def _fake_http(request, _redis):
        sid = request.get("mcp_session_id")
        current[sid] = current.get(sid, 0) + 1
        max_overlap[sid] = max(max_overlap.get(sid, 0), current[sid])
        await asyncio.sleep(0.02)
        current[sid] -= 1
        completed.append(sid)

    affinity._execute_forwarded_http_request = _fake_http  # type: ignore[method-assign]

    sessions = ("sess-a", "sess-b", "sess-a", "sess-a", "sess-b")
    tasks = []
    for i, sid in enumerate(sessions):
        lock = affinity._claim_session_lock(sid)  # pylint: disable=protected-access
        task = asyncio.create_task(
            affinity._dispatch_forwarded(_RedisSink(), "http_forward", {"mcp_session_id": sid}, f"resp-{i}", lock)  # pylint: disable=protected-access
        )
        tasks.append(task)
    await asyncio.gather(*tasks)

    assert len(completed) == 5
    assert max_overlap["sess-a"] == 1, "same-session forwards overlapped"
    assert max_overlap["sess-b"] == 1, "same-session forwards overlapped"


@pytest.mark.asyncio
async def test_dispatch_forwarded_session_lock_timeout_executes_without_ordering(caplog):
    """A stuck predecessor must not deadlock the session: after the lock timeout the forward runs unlocked."""
    # Third-Party
    import asyncio

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    affinity._forward_semaphore = asyncio.Semaphore(8)  # pylint: disable=protected-access

    ran: list[str] = []

    class _RedisSink:
        async def publish(self, *_a, **_k):
            return 1

    async def _fake_http(request, _redis):
        ran.append(request.get("mcp_session_id"))

    affinity._execute_forwarded_http_request = _fake_http  # type: ignore[method-assign]

    lock = affinity._claim_session_lock("sess-stuck")  # pylint: disable=protected-access
    await lock.acquire()  # simulate a stuck predecessor holding the session lock

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"),
    ):
        mock_settings.mcpgateway_affinity_session_lock_timeout = 0.1
        await affinity._dispatch_forwarded(_RedisSink(), "http_forward", {"mcp_session_id": "sess-stuck"}, "resp-x", lock)  # pylint: disable=protected-access

    lock.release()
    assert ran == ["sess-stuck"]
    assert any("executing without per-session ordering" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_session_locks_garbage_collected_when_unreferenced():
    """WeakValueDictionary evicts a session lock once no dispatch task references it."""
    # Standard
    import gc

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    lock = affinity._claim_session_lock("sess-gc")  # pylint: disable=protected-access
    assert "sess-gc" in affinity._session_locks  # pylint: disable=protected-access
    del lock
    gc.collect()
    assert "sess-gc" not in affinity._session_locks  # pylint: disable=protected-access


# ---------------------------------------------------------------------------
# forward_to_owner — generic exception path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_forward_to_owner_returns_retry_safe_error_on_error_before_publish():
    """A Redis exception before publish increments failures and returns a retry-safe 502."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _raises():
        raise RuntimeError("redis kaboom")

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", side_effect=_raises),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 1.0
        result = await affinity.forward_to_owner("other-worker", "sess-1", "POST", "/mcp", {}, b'{"jsonrpc":"2.0","id":3,"method":"tools/list"}', auth_context="ctx")
    assert result["status"] == 502
    payload = _forward_error(result)
    assert payload["id"] == 3
    assert payload["error"]["data"] == {"reason": "forward_error", "retry_safe": True}
    assert affinity._forwarded_request_failures == 1  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_forward_to_owner_returns_retry_safe_504_on_timeout_before_publish():
    """A timeout before anything was published is a 504, but safe to retry: the owner never saw the request."""
    # Standard
    import asyncio

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _times_out():
        raise asyncio.TimeoutError()

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", side_effect=_times_out),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 1.0
        result = await affinity.forward_to_owner("other-worker", "sess-1", "POST", "/mcp", {}, b'{"jsonrpc":"2.0","id":5,"method":"tools/call"}', auth_context="ctx")
    assert result["status"] == 504
    payload = _forward_error(result)
    assert payload["id"] == 5
    assert payload["error"]["data"] == {"reason": "forward_error", "retry_safe": True}
    assert affinity._forwarded_request_timeouts == 1  # pylint: disable=protected-access


@pytest.mark.parametrize(
    ("body", "expected_id"),
    [
        (b"", None),
        (b"not json", None),
        (b'[{"jsonrpc":"2.0","id":1,"method":"tools/list"}]', None),
        (b'{"jsonrpc":"2.0","id":true,"method":"tools/list"}', None),
        (b'{"jsonrpc":"2.0","id":{"nested":1},"method":"tools/list"}', None),
        (b'{"jsonrpc":"2.0","method":"notifications/initialized"}', None),
        (b'{"jsonrpc":"2.0","id":"abc","method":"tools/list"}', "abc"),
        (b'{"jsonrpc":"2.0","id":0,"method":"tools/list"}', 0),
    ],
)
def test_http_forward_failure_response_only_echoes_valid_jsonrpc_ids(body, expected_id):
    """Only a string or number id from a single JSON-RPC object is echoed; anything else becomes null."""
    # First-Party
    from mcpgateway.services.session_affinity import http_forward_failure_response

    result = http_forward_failure_response(body, 502, "forward_error", True, "failed")
    assert result["status"] == 502
    payload = _forward_error(result)
    assert payload["jsonrpc"] == "2.0"
    assert payload["id"] == expected_id
    assert payload["error"] == {"code": -32603, "message": "failed", "data": {"reason": "forward_error", "retry_safe": True}}


@pytest.mark.asyncio
async def test_forward_to_owner_returns_not_retry_safe_error_when_publish_raises():
    """A publish that raises may still have reached the owner, so the 502 is not retry-safe."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedisWithPubSub(response_payload=None)
    fake.publish = AsyncMock(side_effect=RuntimeError("connection reset during publish"))

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 1.0
        result = await affinity.forward_to_owner("other-worker", "sess-1", "POST", "/mcp", {}, b'{"jsonrpc":"2.0","id":"x","method":"tools/call"}', auth_context="ctx")
    assert result["status"] == 502
    payload = _forward_error(result)
    assert payload["id"] == "x"
    assert payload["error"]["data"] == {"reason": "forward_error", "retry_safe": False}
    assert affinity._forwarded_request_failures == 1  # pylint: disable=protected-access
    assert fake.last_pubsub.closed is True, "PubSub was not closed"


# ---------------------------------------------------------------------------
# close_session_affinity — ImportError branch for notification service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_session_affinity_tolerates_notification_service_runtime_error():
    """If close_notification_service raises RuntimeError (not initialised), the closer swallows it."""
    # First-Party
    from mcpgateway.services.session_affinity import close_session_affinity, init_session_affinity

    init_session_affinity(enable_notifications=False)

    async def _raises():
        raise RuntimeError("notification service not initialised")

    with patch("mcpgateway.services.notification_service.close_notification_service", side_effect=_raises):
        await close_session_affinity()  # should not raise


# ---------------------------------------------------------------------------
# forward_request_to_owner — dead-worker race where another worker reclaims first
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_forward_request_to_owner_forwards_to_new_owner_when_reclaim_lost():
    """Dead owner + CAS reclaim returns 0 (another worker won) → re-read owner and forward to them."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    # Custom fake that flips the owner key between GET and EVAL to simulate the race:
    # 1. First GET of owner key returns dead-worker
    # 2. EVAL CAS fails (returns 0) because the key has already been overwritten
    # 3. Second GET returns the new owner (not us)
    # We then forward to that new owner.
    class _RaceRedis(_FakeRedisWithListen):
        def __init__(self):
            super().__init__(response_payload=orjson.dumps({"result": {"race": "forwarded"}}))
            self.store["mcpgw:pool_owner:sess-1"] = b"dead-worker"
            # No heartbeat for dead-worker → _is_worker_alive returns False.
            self.get_call_count = 0

        async def get(self, key):
            self.get_call_count += 1
            if key == "mcpgw:pool_owner:sess-1":
                if self.get_call_count == 1:
                    return b"dead-worker"
                # After CAS fails, simulate the key being overwritten by another worker.
                self.store[key] = b"new-owner"
                return b"new-owner"
            return self.store.get(key)

        async def eval(self, script, numkeys, *args):
            # Dead-worker reclaim CAS: simulate "another worker already won the race" by returning 0
            # regardless of input.
            if len(args) == 4:
                self.eval_calls.append((script, args[:numkeys], args[numkeys:]))
                return 0
            return await super().eval(script, numkeys, *args)

    fake = _RaceRedis()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        mock_settings.mcpgateway_session_affinity_ttl = 300
        result = await affinity.forward_request_to_owner("sess-1", {"method": "tools/list"}, "ctx")

    assert result == {"result": {"race": "forwarded"}}
    # Forwarded to the new owner's channel (not the dead one).
    assert any(c == "mcpgw:pool_rpc:new-owner" for c, _ in fake.published)


# ---------------------------------------------------------------------------
# start_rpc_listener — outer-except branch (Redis raises during setup)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_rpc_listener_logs_warning_when_setup_raises(caplog):
    """If the initial Redis access throws, the outer `except` swallows and logs at WARNING."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _raises():
        raise RuntimeError("redis client failed to construct")

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", side_effect=_raises),
        caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        await affinity.start_rpc_listener()
    assert any("RPC/HTTP listener failed" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# _execute_forwarded_request — edge cases for non-2xx response bodies
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_forwarded_request_propagates_jsonrpc_error_from_non_2xx_response():
    """500 response with a JSON-RPC error body → propagate the inner error verbatim."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    error_body = {"jsonrpc": "2.0", "error": {"code": -32601, "message": "method not found"}, "id": 1}
    client = _FakeHttpxClient(response=_FakeHttpResponse(500, json_body=error_body))

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity._execute_forwarded_request(_sign_forward({"method": "tools/list", "params": {}, "headers": {}, "req_id": 1, "mcp_session_id": "sess"}))  # pylint: disable=protected-access

    assert result == {"error": {"code": -32601, "message": "method not found"}}


@pytest.mark.asyncio
async def test_execute_forwarded_request_handles_non_dict_non_2xx_json_body():
    """A 500 response with a JSON LIST (not dict) still produces a wrapped JSON-RPC error."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    # JSON is a list, not a dict — triggers the `if not isinstance(response_data, dict): response_data = {}`
    # defensive path.
    client = _FakeHttpxClient(response=_FakeHttpResponse(500, json_body=["unexpected", "array", "body"], text_body="Unexpected JSON array"))

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity._execute_forwarded_request(_sign_forward({"method": "tools/list", "params": {}, "headers": {}, "req_id": 1, "mcp_session_id": "s"}))  # pylint: disable=protected-access

    assert "error" in result
    assert result["error"]["code"] == -32603
    assert "HTTP 500" in result["error"]["message"]


@pytest.mark.asyncio
async def test_execute_forwarded_request_handles_non_2xx_with_non_json_body():
    """A 500 response whose body is NOT valid JSON → wrapped error with truncated text fallback."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    client = _FakeHttpxClient(response=_FakeHttpResponse(500, json_body=None, text_body="Internal Server Error HTML page"))

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        result = await affinity._execute_forwarded_request(_sign_forward({"method": "tools/list", "params": {}, "headers": {}, "req_id": 1, "mcp_session_id": "s"}))  # pylint: disable=protected-access

    assert "error" in result
    assert result["error"]["code"] == -32603
    assert "HTTP 500" in result["error"]["message"]


# ---------------------------------------------------------------------------
# _execute_forwarded_http_request — redis/channel missing guard + error-publish failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_skips_publish_when_redis_is_none():
    """If redis is None, don't try to publish — just execute and return without logging an error."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    response = _FakeHttpResponse(200, text_body="ok")
    client = _FakeHttpxClient(response=response)

    request = {
        "response_channel": None,  # no channel → skip publish
        "method": "POST",
        "path": "/mcp",
        "headers": {},
        "body": "",
        "mcp_session_id": "sess-no-channel",
    }

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        # Should complete without raising and without a redis.publish call.
        await affinity._execute_forwarded_http_request(request, redis=None)  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_forward_request_to_owner_returns_none_when_reclaimed_key_vanishes():
    """Reclaim CAS lost AND the subsequent re-read shows the owner key gone → execute locally (None)."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    class _VanishingRedis(_FakeRedis):
        def __init__(self):
            super().__init__()
            self.store["mcpgw:pool_owner:sess-1"] = b"dead-worker"
            self.get_call_count = 0

        async def get(self, key):
            self.get_call_count += 1
            if key == "mcpgw:pool_owner:sess-1":
                if self.get_call_count == 1:
                    return b"dead-worker"
                # Key vanished between the CAS fail and the re-read.
                return None
            return self.store.get(key)

        async def eval(self, script, numkeys, *args):
            # Reclaim CAS always returns 0 (another worker reclaimed then lost + cleaned up).
            if len(args) == 4:
                self.eval_calls.append((script, args[:numkeys], args[numkeys:]))
                return 0
            return await super().eval(script, numkeys, *args)

    fake = _VanishingRedis()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        mock_settings.mcpgateway_session_affinity_ttl = 300
        result = await affinity.forward_request_to_owner("sess-1", {"method": "tools/list"}, "ctx")
    assert result is None


@pytest.mark.asyncio
async def test_forward_request_to_owner_returns_none_when_reclaim_race_makes_us_owner():
    """Reclaim CAS lost, but the re-read shows we ended up as owner → execute locally."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity, get_worker_id

    affinity = SessionAffinity()

    class _WeAreOwnerRedis(_FakeRedis):
        def __init__(self):
            super().__init__()
            self.store["mcpgw:pool_owner:sess-1"] = b"dead-worker"
            self.get_call_count = 0

        async def get(self, key):
            self.get_call_count += 1
            if key == "mcpgw:pool_owner:sess-1":
                if self.get_call_count == 1:
                    return b"dead-worker"
                # After losing the CAS, the re-read shows WE are now the owner (via concurrent claim).
                return get_worker_id().encode()
            return self.store.get(key)

        async def eval(self, script, numkeys, *args):
            if len(args) == 4:
                self.eval_calls.append((script, args[:numkeys], args[numkeys:]))
                return 0
            return await super().eval(script, numkeys, *args)

    fake = _WeAreOwnerRedis()
    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake)),
    ):
        mock_settings.mcpgateway_session_affinity_enabled = True
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        mock_settings.mcpgateway_session_affinity_ttl = 300
        result = await affinity.forward_request_to_owner("sess-1", {"method": "tools/list"}, "ctx")
    assert result is None


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_preserves_authorization_for_csrf_bypass():
    """The originating ``Authorization`` bearer is copied onto the trusted-internal dispatch.

    The CSRF middleware short-circuits on bearer-tokened requests; without
    preserving the original ``Authorization`` header, the affinity dispatch to
    ``/_internal/mcp/rpc`` 403s on CSRF even though the trusted-internal gate
    itself is satisfied. Mirrors the Rust runtime forward path.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    response = _FakeHttpResponse(200, text_body="ok")
    response.headers = {"content-type": "application/json"}
    client = _FakeHttpxClient(response=response)

    jsonrpc_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    request = {
        "response_channel": "mcpgw:pool_http_response:req-auth",
        "method": "POST",
        "path": "/mcp",
        "headers": {"authorization": "Bearer original-jwt"},  # lowercased like the wire
        "body": jsonrpc_body.hex(),
        "mcp_session_id": "sess-auth-bypass",
        "auth_context": "ctx",
    }
    _sign_forward(request)

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(request, fake)  # pylint: disable=protected-access

    assert client.last_post_kwargs is not None
    sent_headers = client.last_post_kwargs["headers"]
    assert sent_headers.get("authorization") == "Bearer original-jwt"


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_rejects_unsigned_context():
    """Executor side: a forwarded payload without a valid auth-context signature is rejected, not dispatched.

    Closes the Redis signing oracle: a writer to the pub/sub channel needs no
    secret, so the owner must not re-stamp an unverified context with a valid
    runtime-auth token. A missing ``auth_context`` (and thus a missing
    ``forward_sig``) fails closed: a 403 is published and the trusted
    endpoint is never called.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    response = _FakeHttpResponse(200, text_body="ok")
    response.headers = {"content-type": "application/json"}
    client = _FakeHttpxClient(response=response)

    jsonrpc_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    request = {
        "response_channel": "mcpgw:pool_http_response:req-noctx",
        "method": "POST",
        "path": "/mcp",
        "headers": {},
        "body": jsonrpc_body.hex(),
        "mcp_session_id": "sess-no-ctx",
        # No "auth_context"/"forward_sig" on purpose: must fail closed.
    }

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(request, fake)  # pylint: disable=protected-access

    # Never dispatched: the trusted endpoint was not called.
    assert client.last_post_kwargs is None
    # A 403 was published back to the requester.
    chan, payload = fake.published[0]
    assert chan == "mcpgw:pool_http_response:req-noctx"
    decoded = orjson.loads(payload)
    assert decoded["status"] == 403
    # Failure counter incremented.
    assert affinity._forwarded_request_failures == 1  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_rejects_forged_signature():
    """The core oracle case: an arbitrary injected context with an invalid signature is refused.

    A Redis writer can supply any ``auth_context`` (e.g. an admin context) but
    cannot produce a valid signature without the secret. The owner must refuse to
    re-stamp it with a valid runtime-auth token: 403 published, never dispatched.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, text_body="ok"))

    jsonrpc_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    request = {
        "response_channel": "mcpgw:pool_http_response:req-forged",
        "method": "POST",
        "path": "/mcp",
        "headers": {},
        "body": jsonrpc_body.hex(),
        "mcp_session_id": "sess-forged",
        "auth_context": "forged-admin-ctx",
        "forward_sig": "deadbeef" * 8,  # not a valid HMAC for this envelope
    }

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(request, fake)  # pylint: disable=protected-access

    assert client.last_post_kwargs is None  # never dispatched
    decoded = orjson.loads(fake.published[0][1])
    assert decoded["status"] == 403


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_rejects_signature_bound_to_other_session():
    """A signature valid for a different session id is rejected, blocking cross-session replay.

    ``mcp_session_id`` is part of the signed envelope, so lifting a valid envelope
    onto another session (by rewriting ``mcp_session_id``) invalidates the signature.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.auth_context import FORWARD_SIG_FIELD, sign_redis_forward_envelope  # pylint: disable=import-outside-toplevel
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, text_body="ok"))

    jsonrpc_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    ctx = "victim-ctx"
    request = {
        "response_channel": "mcpgw:pool_http_response:req-replay",
        "method": "POST",
        "path": "/mcp",
        "headers": {},
        "body": jsonrpc_body.hex(),
        "mcp_session_id": "victim-session",
        "auth_context": ctx,
    }
    # Sign for victim-session, then replay under a different session id without re-signing.
    request[FORWARD_SIG_FIELD] = sign_redis_forward_envelope(request)
    request["mcp_session_id"] = "attacker-session"

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(request, fake)  # pylint: disable=protected-access

    assert client.last_post_kwargs is None  # cross-session replay refused
    decoded = orjson.loads(fake.published[0][1])
    assert decoded["status"] == 403


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_preserves_custom_auth_header():
    """Executor side: the bearer is preserved under the CONFIGURED auth header.

    On a deployment with ``AUTH_HEADER_NAME=X-MCP-Gateway-Auth`` the CSRF bearer
    short-circuit keys on that header, so hardcoding ``authorization`` would drop
    the bearer and risk a 403 on the inner dispatch.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    response = _FakeHttpResponse(200, text_body="ok")
    response.headers = {"content-type": "application/json"}
    client = _FakeHttpxClient(response=response)

    jsonrpc_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    request = {
        "response_channel": "mcpgw:pool_http_response:req-customauth",
        "method": "POST",
        "path": "/mcp",
        "headers": {"x-mcp-gateway-auth": "Bearer custom-tok", "X-Context-Forge-Gateway-Id": "selected-gateway"},
        "body": jsonrpc_body.hex(),
        "mcp_session_id": "sess-custom",
        "auth_context": "encoded-ctx",
    }
    _sign_forward(request)

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        mock_settings.auth_header_name = "X-MCP-Gateway-Auth"
        await affinity._execute_forwarded_http_request(request, fake)  # pylint: disable=protected-access

    assert client.last_post_kwargs is not None
    headers = client.last_post_kwargs["headers"]
    # Configured header preserved (lowercased); hardcoded "authorization" is NOT used.
    assert headers["x-mcp-gateway-auth"] == "Bearer custom-tok"
    assert headers["x-context-forge-gateway-id"] == "selected-gateway"
    assert "authorization" not in headers


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_acks_non_post_lifecycle_requests():
    """Lifecycle methods (DELETE, GET) don't carry a JSON-RPC body, so the owner just acks 200 without dispatching."""
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, text_body="ok"))

    request = _sign_forward(
        {
            "response_channel": "r",
            "method": "DELETE",
            "path": "/mcp",
            "query_string": "",
            "headers": {},
            "body": "",
            "mcp_session_id": "sess-delete",
        }
    )

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(request, fake)  # pylint: disable=protected-access

    # Acked without invoking the in-process dispatch.
    assert client.last_post_kwargs is None
    decoded = orjson.loads(fake.published[0][1])
    assert decoded["status"] == 200


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_acks_notification_method_without_dispatch():
    """``notifications/*`` methods need no upstream round-trip — owner acks 202 without dispatching.

    MCP notification messages are fire-and-forget; the originating worker
    already accepted the notification. The owner just acknowledges receipt.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, text_body="should-not-be-used"))

    jsonrpc_body = orjson.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
    request = _sign_forward(
        {
            "response_channel": "mcpgw:pool_http_response:req-notif",
            "method": "POST",
            "path": "/mcp",
            "headers": {},
            "body": jsonrpc_body.hex(),
            "mcp_session_id": "sess-notif",
        }
    )

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(request, fake)  # pylint: disable=protected-access

    # The dispatch helper was never invoked.
    assert client.last_post_kwargs is None
    # A 202 ack was published for the notification.
    chan, payload = fake.published[0]
    assert chan == "mcpgw:pool_http_response:req-notif"
    decoded = orjson.loads(payload)
    assert decoded["status"] == 202


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_initialises_params_when_missing_for_server_id_injection():
    """When the JSON-RPC body has no ``params`` key, the executor synthesises one before injecting ``server_id``.

    Pins the defensive branch in the server-id-injection path: a request body
    that arrives without ``params`` (or with a non-dict params) still routes
    to the correct virtual server because the executor populates an empty
    dict and writes the server_id into it.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    response = _FakeHttpResponse(200, text_body="ok")
    response.headers = {"content-type": "application/json"}
    client = _FakeHttpxClient(response=response)

    # Body has NO "params" key — the executor must initialise it before writing server_id.
    jsonrpc_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "id": 1})
    request = {
        "response_channel": "mcpgw:pool_http_response:req-no-params",
        "method": "POST",
        "path": "/servers/srv-17/mcp",
        "headers": {},
        "body": jsonrpc_body.hex(),
        "mcp_session_id": "sess-no-params",
        "auth_context": "ctx-params",
    }
    _sign_forward(request)

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(request, fake)  # pylint: disable=protected-access

    # The dispatch ran and the synthesised params carries the parsed server_id.
    assert client.last_post_kwargs is not None
    sent_body = orjson.loads(client.last_post_kwargs["content"])
    assert sent_body["params"] == {"server_id": "srv-17"}


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_dispatches_in_process_via_asgi_transport():
    """The forward is dispatched IN-PROCESS via ``post_rpc_in_process``, not over the loopback socket.


    This is the load-bearing change behind the #4557 fix. A real
    ``httpx.AsyncClient`` to ``http://127.0.0.1:4444/_internal/mcp/rpc`` would
    hit the shared gunicorn socket and let the kernel route it to an arbitrary
    worker that didn't hold the upstream session. The shared helper dispatches
    in-process via ``httpx.ASGITransport`` (asserted directly in
    ``tests/unit/mcpgateway/utils/test_internal_http.py``), keeping the
    re-entered ``/_internal/mcp/rpc`` handler in *this* worker, so the bound
    ``UpstreamSessionRegistry`` entry actually serves the request.
    """
    # Third-Party
    import meteorjson as orjson

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    fake = _FakeRedis()
    client = _FakeHttpxClient(response=_FakeHttpResponse(200, text_body="ok"))

    jsonrpc_body = orjson.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    request = {
        "response_channel": "r",
        "method": "POST",
        "path": "/mcp",
        "query_string": "",
        "headers": {},
        "body": jsonrpc_body.hex(),
        "mcp_session_id": "sess-asgi",
        "auth_context": "ctx-asgi",
    }
    _sign_forward(request)

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(request, fake)  # pylint: disable=protected-access

    # The in-process helper was invoked with the edge auth context (its ASGI
    # transport usage is asserted in test_internal_http.py).
    assert client.last_post_kwargs is not None, "post_rpc_in_process was never called"
    assert client.last_post_kwargs["auth_context"] == "ctx-asgi"


@pytest.mark.asyncio
async def test_execute_forwarded_http_request_logs_debug_when_error_publish_also_fails(caplog):
    """If the internal call fails AND the error-response publish also fails, swallow at debug."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    client = _FakeHttpxClient(raise_exc=RuntimeError("internal crash"))

    class _FailingPublishRedis:
        async def publish(self, *_a, **_k):
            raise RuntimeError("publish lost redis")

    request = {
        "response_channel": "resp-err",
        "method": "POST",
        "path": "/mcp",
        "headers": {},
        "body": "",
        "mcp_session_id": "sess-fail",
    }

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        patch("mcpgateway.services.session_affinity.post_rpc_in_process", new=client.as_post_rpc),
        caplog.at_level("DEBUG", logger="mcpgateway.services.session_affinity"),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 5.0
        await affinity._execute_forwarded_http_request(request, _FailingPublishRedis())  # pylint: disable=protected-access

    assert any("Failed to publish error response" in rec.getMessage() for rec in caplog.records)


# --------------------------------------------------------------------------
# GET-stream listener claims (ADR-052)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_listener_claim_first_wins_second_loses(monkeypatch):
    """Two GETs for the same session: first claim wins, second sees CONFLICT (ADR-052)."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import ListenerClaimResult, SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "memory", raising=False)
    monkeypatch.setattr(settings, "mcp_get_stream_listener_ttl_seconds", 30, raising=False)
    affinity = SessionAffinity()
    sid = "sess-listener-1"

    assert await affinity.claim_listener(sid, "conn-A") is ListenerClaimResult.WON
    assert await affinity.claim_listener(sid, "conn-B") is ListenerClaimResult.CONFLICT


@pytest.mark.asyncio
async def test_listener_heartbeat_refreshes_only_for_owner(monkeypatch):
    """Heartbeat must succeed for the holder and fail for any other connection."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "memory", raising=False)
    monkeypatch.setattr(settings, "mcp_get_stream_listener_ttl_seconds", 30, raising=False)
    affinity = SessionAffinity()
    sid = "sess-listener-2"

    await affinity.claim_listener(sid, "conn-owner")
    assert await affinity.heartbeat_listener(sid, "conn-owner") is True
    assert await affinity.heartbeat_listener(sid, "conn-intruder") is False


@pytest.mark.asyncio
async def test_listener_release_only_owner_then_new_can_claim(monkeypatch):
    """Release is owner-conditional; after release, a new connection can claim."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import ListenerClaimResult, SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "memory", raising=False)
    monkeypatch.setattr(settings, "mcp_get_stream_listener_ttl_seconds", 30, raising=False)
    affinity = SessionAffinity()
    sid = "sess-listener-3"

    await affinity.claim_listener(sid, "conn-A")
    # Wrong connection-id can't release someone else's claim.
    assert await affinity.release_listener(sid, "conn-other") is False
    assert await affinity.claim_listener(sid, "conn-other") is ListenerClaimResult.CONFLICT
    # Owner releases successfully and a new claim can land.
    assert await affinity.release_listener(sid, "conn-A") is True
    assert await affinity.claim_listener(sid, "conn-B") is ListenerClaimResult.WON


@pytest.mark.asyncio
async def test_listener_claim_expires_with_ttl(monkeypatch):
    """An expired in-memory claim is reclaimable without explicit release."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import ListenerClaimResult, SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "memory", raising=False)
    monkeypatch.setattr(settings, "mcp_get_stream_listener_ttl_seconds", 0, raising=False)
    affinity = SessionAffinity()
    sid = "sess-listener-4"

    assert await affinity.claim_listener(sid, "conn-old") is ListenerClaimResult.WON
    # ttl=0 → claim expires immediately on the next purge sweep.
    await asyncio.sleep(0.05)
    assert await affinity.claim_listener(sid, "conn-new") is ListenerClaimResult.WON


@pytest.mark.asyncio
async def test_listener_claim_concurrent_race_exactly_one_winner(monkeypatch):
    """Concurrent claim_listener calls on the same session: exactly one returns WON.

    Pins the in-memory backend's ``asyncio.Lock`` contract — accidentally
    removing the lock would only break under load, which a sequential test
    would never catch.
    """
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import ListenerClaimResult, SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "memory", raising=False)
    monkeypatch.setattr(settings, "mcp_get_stream_listener_ttl_seconds", 30, raising=False)
    affinity = SessionAffinity()
    sid = "sess-race"

    results = await asyncio.gather(
        affinity.claim_listener(sid, "conn-A"),
        affinity.claim_listener(sid, "conn-B"),
        affinity.claim_listener(sid, "conn-C"),
    )
    won = [r for r in results if r is ListenerClaimResult.WON]
    conflict = [r for r in results if r is ListenerClaimResult.CONFLICT]
    assert len(won) == 1, f"expected exactly one WON, got {results}"
    assert len(conflict) == 2, f"expected two CONFLICT, got {results}"


@pytest.mark.asyncio
async def test_listener_claim_invalid_session_id_rejected(monkeypatch):
    """Malformed session ids return UNAVAILABLE (defence-in-depth — caller shouldn't 409 a bad input)."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import ListenerClaimResult, SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "memory", raising=False)
    affinity = SessionAffinity()

    assert await affinity.claim_listener("bad/id!", "conn-X") is ListenerClaimResult.UNAVAILABLE
    assert await affinity.heartbeat_listener("bad/id!", "conn-X") is False
    assert await affinity.release_listener("bad/id!", "conn-X") is False


def test_log_redis_listener_error_classifies_by_exception_type(caplog):
    """Operator-facing log levels: transient/config/unknown classification matrix.

    The classifier is the operator's only signal during a Redis incident
    — a regression that conflated config errors with transient blips
    would quietly mute the warning needed to spot credential rotations
    or Lua script drift.
    """
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity  # pylint: disable=import-outside-toplevel

    pytest.importorskip("redis")
    # Third-Party
    from redis import exceptions as redis_exc  # pylint: disable=import-outside-toplevel

    sid = "sess-classify"

    # Transient errors stay at debug — should NOT appear in WARNING capture.
    with caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"):
        SessionAffinity._log_redis_listener_error("claim", sid, redis_exc.ConnectionError("conn refused"))
        SessionAffinity._log_redis_listener_error("heartbeat", sid, redis_exc.TimeoutError("redis timeout"))
    assert "ConnectionError" not in caplog.text
    assert "TimeoutError" not in caplog.text
    caplog.clear()

    # Config / protocol errors escalate to warning.
    with caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"):
        SessionAffinity._log_redis_listener_error("claim", sid, redis_exc.AuthenticationError("invalid creds"))
        SessionAffinity._log_redis_listener_error("release", sid, redis_exc.ResponseError("WRONGTYPE"))
        SessionAffinity._log_redis_listener_error("heartbeat", sid, redis_exc.NoScriptError("script unknown"))
    assert "AuthenticationError" in caplog.text
    assert "ResponseError" in caplog.text
    assert "NoScriptError" in caplog.text
    caplog.clear()

    # Unknown / programming errors get warning + traceback.
    with caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"):
        SessionAffinity._log_redis_listener_error("claim", sid, OSError("unexpected"))
    assert "OSError" in caplog.text or "unexpected" in caplog.text


# --------------------------------------------------------------------------
# Redis-backed listener-claim coverage. The earlier listener-claim tests
# all use cache_type=memory; the Redis branches (the authoritative
# multi-node path) had zero coverage. Stub out get_redis_client so we
# exercise the SET-NX / Lua-eval call shapes without a real Redis.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_listener_claim_redis_won_when_set_nx_returns_true(monkeypatch):
    """Redis SET NX returning truthy → WON."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import ListenerClaimResult, SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "redis", raising=False)
    monkeypatch.setattr(settings, "mcp_get_stream_listener_ttl_seconds", 30, raising=False)

    fake_redis = MagicMock()
    fake_redis.set = AsyncMock(return_value=True)
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake_redis))

    affinity = SessionAffinity()
    assert await affinity.claim_listener("sess-x", "conn-1") is ListenerClaimResult.WON
    fake_redis.set.assert_awaited_once()
    args, kwargs = fake_redis.set.call_args
    assert kwargs.get("nx") is True
    assert kwargs.get("ex") == 30


@pytest.mark.asyncio
async def test_listener_claim_redis_conflict_when_set_nx_returns_false(monkeypatch):
    """Redis SET NX returning falsy → CONFLICT (slot already held)."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import ListenerClaimResult, SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "redis", raising=False)

    fake_redis = MagicMock()
    fake_redis.set = AsyncMock(return_value=None)
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake_redis))

    affinity = SessionAffinity()
    assert await affinity.claim_listener("sess-y", "conn-2") is ListenerClaimResult.CONFLICT


@pytest.mark.asyncio
async def test_listener_claim_redis_unavailable_when_client_missing(monkeypatch):
    """``cache_type=redis`` but ``get_redis_client`` returns None → UNAVAILABLE."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import ListenerClaimResult, SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "redis", raising=False)
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=None))

    affinity = SessionAffinity()
    assert await affinity.claim_listener("sess-z", "conn-3") is ListenerClaimResult.UNAVAILABLE


@pytest.mark.asyncio
async def test_listener_claim_redis_unavailable_when_set_raises(monkeypatch):
    """Any exception from ``redis.set`` → UNAVAILABLE (NOT CONFLICT). Critical: 503 vs 409 split."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import ListenerClaimResult, SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "redis", raising=False)

    fake_redis = MagicMock()
    fake_redis.set = AsyncMock(side_effect=ConnectionError("redis down"))
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake_redis))

    affinity = SessionAffinity()
    assert await affinity.claim_listener("sess-q", "conn-4") is ListenerClaimResult.UNAVAILABLE


@pytest.mark.asyncio
async def test_listener_heartbeat_redis_eval_round_trips(monkeypatch):
    """Redis heartbeat eval returning 1 → True (still owner); 0 → False (lost)."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "redis", raising=False)

    fake_redis = MagicMock()
    fake_redis.eval = AsyncMock(return_value=1)
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake_redis))

    affinity = SessionAffinity()
    assert await affinity.heartbeat_listener("sess-h", "conn-1") is True

    fake_redis.eval = AsyncMock(return_value=0)
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake_redis))
    assert await affinity.heartbeat_listener("sess-h", "conn-1") is False


@pytest.mark.asyncio
async def test_listener_heartbeat_redis_returns_false_on_exception(monkeypatch):
    """A heartbeat that raises returns False (caller closes the stream)."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "redis", raising=False)

    fake_redis = MagicMock()
    fake_redis.eval = AsyncMock(side_effect=ConnectionError("redis down"))
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake_redis))

    affinity = SessionAffinity()
    assert await affinity.heartbeat_listener("sess-h", "conn-1") is False


@pytest.mark.asyncio
async def test_listener_release_redis_eval_round_trips(monkeypatch):
    """Redis release eval returning 1 → True (released); 0 → False (not owner)."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "redis", raising=False)

    fake_redis = MagicMock()
    fake_redis.eval = AsyncMock(return_value=1)
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake_redis))

    affinity = SessionAffinity()
    assert await affinity.release_listener("sess-r", "conn-1") is True

    fake_redis.eval = AsyncMock(return_value=0)
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake_redis))
    assert await affinity.release_listener("sess-r", "conn-1") is False


@pytest.mark.asyncio
async def test_listener_release_redis_returns_false_on_exception(monkeypatch):
    """A release that raises returns False (best-effort cleanup)."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "redis", raising=False)

    fake_redis = MagicMock()
    fake_redis.eval = AsyncMock(side_effect=ConnectionError("redis down"))
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=fake_redis))

    affinity = SessionAffinity()
    assert await affinity.release_listener("sess-r", "conn-1") is False


@pytest.mark.asyncio
async def test_listener_heartbeat_returns_false_when_redis_client_none(monkeypatch):
    """``get_redis_client`` returning ``None`` short-circuits heartbeat to False."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "redis", raising=False)
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=None))

    affinity = SessionAffinity()
    assert await affinity.heartbeat_listener("sess-none", "conn-1") is False


@pytest.mark.asyncio
async def test_listener_release_returns_false_when_redis_client_none(monkeypatch):
    """``get_redis_client`` returning ``None`` short-circuits release to False."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.session_affinity import SessionAffinity

    monkeypatch.setattr(settings, "cache_type", "redis", raising=False)
    monkeypatch.setattr("mcpgateway.utils.redis_client.get_redis_client", AsyncMock(return_value=None))

    affinity = SessionAffinity()
    assert await affinity.release_listener("sess-none", "conn-1") is False


def test_log_redis_listener_error_falls_back_when_redis_module_absent(monkeypatch, caplog):
    """If the ``redis`` package is not importable, fall back to a plain warning.

    This branch fires only on a degraded install where redis-py was removed
    but cache_type=redis was left configured — an operator-visible edge case
    that still needs to surface the original exception.
    """
    # Standard
    import builtins
    import sys

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    real_import = builtins.__import__

    def blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "redis" and fromlist and "exceptions" in fromlist:
            raise ImportError("redis not installed")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setitem(sys.modules, "redis", None)
    monkeypatch.setattr(builtins, "__import__", blocked_import)

    sid = "sess-noredis"
    with caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"):
        SessionAffinity._log_redis_listener_error("claim", sid, RuntimeError("boom"))
    assert "Listener-claim" in caplog.text
    assert sid in caplog.text


# ---------------------------------------------------------------------------
# _attach_envelope_trace_context / _detach_envelope_trace_context helpers
# (lines 88, 91-97, 108, 110, 112-114)
# ---------------------------------------------------------------------------


def test_attach_envelope_trace_context_returns_none_on_import_error(monkeypatch):
    """When opentelemetry is not importable, the function returns None without raising."""
    import builtins

    # First-Party
    from mcpgateway.services import session_affinity as sa

    real_import = builtins.__import__

    def _block_otel(name, globals=None, locals=None, fromlist=(), level=0):  # noqa: A002
        if "opentelemetry" in name:
            raise ImportError("opentelemetry not installed")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _block_otel)
    result = sa._attach_envelope_trace_context({"traceparent": "00-abc-def-01"})  # pylint: disable=protected-access
    assert result is None


def test_attach_envelope_trace_context_returns_none_when_no_traceparent():
    """Without a traceparent header the function returns None (no attach)."""
    # First-Party
    from mcpgateway.services import session_affinity as sa

    result = sa._attach_envelope_trace_context({"content-type": "application/json"})  # pylint: disable=protected-access
    assert result is None


def test_attach_envelope_trace_context_returns_none_on_empty_headers():
    """Empty or None header dict: function returns None."""
    # First-Party
    from mcpgateway.services import session_affinity as sa

    assert sa._attach_envelope_trace_context(None) is None  # pylint: disable=protected-access
    assert sa._attach_envelope_trace_context({}) is None  # pylint: disable=protected-access


def test_attach_envelope_trace_context_attaches_context_with_traceparent():
    """When traceparent is present and otel is importable, attach runs with the extracted context."""
    pytest.importorskip("opentelemetry.context", reason="opentelemetry not installed")
    # First-Party
    from mcpgateway.services import session_affinity as sa

    # Mock attach: a real attach would leak the span into this thread's context
    # and poison every test that runs afterwards.
    with patch("opentelemetry.context.attach", return_value="token") as mock_attach:
        result = sa._attach_envelope_trace_context(  # pylint: disable=protected-access
            {"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"}
        )
    assert result == "token"
    mock_attach.assert_called_once()
    attached_context = mock_attach.call_args.args[0]
    assert attached_context is not None


def test_attach_envelope_trace_context_returns_none_on_attach_exception():
    """If otel_context.attach raises, the broad except returns None."""
    pytest.importorskip("opentelemetry.context", reason="opentelemetry not installed")
    # First-Party
    from mcpgateway.services import session_affinity as sa

    with patch("opentelemetry.context.attach", side_effect=RuntimeError("attach boom")):
        result = sa._attach_envelope_trace_context(  # pylint: disable=protected-access
            {"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"}
        )
    assert result is None


def test_detach_envelope_trace_context_noop_on_none():
    """Passing None to detach is a documented no-op; must not raise."""
    # First-Party
    from mcpgateway.services import session_affinity as sa

    sa._detach_envelope_trace_context(None)  # pylint: disable=protected-access  # must not raise


def test_detach_envelope_trace_context_calls_otel_detach():
    """When a valid token is passed and opentelemetry is importable, detach is called."""
    pytest.importorskip("opentelemetry.context", reason="opentelemetry not installed")
    # First-Party
    from mcpgateway.services import session_affinity as sa

    detached = {}

    def _fake_detach(token):
        detached["token"] = token

    with patch("opentelemetry.context.detach", _fake_detach):
        token = object()
        sa._detach_envelope_trace_context(token)  # pylint: disable=protected-access

    assert "token" in detached
    assert detached["token"] is token


def test_detach_envelope_trace_context_swallows_exceptions(monkeypatch):
    """If otel_context.detach raises, the broad-except swallows it silently."""
    import builtins

    # First-Party
    from mcpgateway.services import session_affinity as sa

    real_import = builtins.__import__

    def _boom_otel(name, globals=None, locals=None, fromlist=(), level=0):  # noqa: A002
        if "opentelemetry" in name:
            raise ImportError("not installed")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _boom_otel)
    # Should not raise even though otel import fails.
    sa._detach_envelope_trace_context(object())  # pylint: disable=protected-access


# ---------------------------------------------------------------------------
# close_all cancels _forward_tasks; drain_all must NOT (SIGHUP safety)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_all_cancels_inflight_forward_tasks():
    """close_all (true shutdown) must cancel and await any in-progress _forward_tasks."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _forever():
        await asyncio.Event().wait()

    task = asyncio.create_task(_forever(), name="fake-forward-task")
    affinity._forward_tasks.add(task)  # pylint: disable=protected-access

    await affinity.close_all()

    assert task.cancelled()
    assert not affinity._forward_tasks  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_drain_all_preserves_inflight_forward_tasks():
    """drain_all (SIGHUP/cert-rotation path) must NOT cancel in-flight forwards.

    Cancelling them on a routine cert rotation would surface spurious
    ``mcpgateway_pool_rpc_forward_timeout`` errors to callers whose requests
    would otherwise have succeeded.
    """
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _forever():
        await asyncio.Event().wait()

    task = asyncio.create_task(_forever(), name="fake-forward-task")
    affinity._forward_tasks.add(task)  # pylint: disable=protected-access

    await affinity.drain_all()
    await asyncio.sleep(0)

    assert not task.cancelled()
    assert not task.done()

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# ---------------------------------------------------------------------------
# _dispatch_forwarded broad-except path (lines 1090-1091)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_forwarded_logs_exception_and_does_not_reraise(caplog):
    """When _execute_bounded raises, the broad-except logs a warning and swallows it."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    async def _boom_execute(redis, forward_type, request, response_channel):
        raise RuntimeError("execute boom")

    affinity._execute_bounded = _boom_execute  # pylint: disable=protected-access

    with caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"):
        await affinity._dispatch_forwarded(  # pylint: disable=protected-access
            redis=MagicMock(),
            forward_type="rpc_forward",
            request={"mcp_session_id": "sess-abc"},
            response_channel="reply-channel",
            session_lock=None,
        )

    assert any("Forwarded rpc_forward execution failed" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# _on_forward_task_done — cancelled and exception paths (lines 1100-1104)
# ---------------------------------------------------------------------------


def test_on_forward_task_done_discards_cancelled_task():
    """A cancelled task is discarded from _forward_tasks; no warning is logged."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    task = MagicMock()
    task.cancelled.return_value = True
    affinity._forward_tasks.add(task)  # pylint: disable=protected-access

    affinity._on_forward_task_done(task)  # pylint: disable=protected-access

    assert task not in affinity._forward_tasks  # pylint: disable=protected-access
    # task.exception should NOT have been called (early return after cancelled check)
    task.exception.assert_not_called()


def test_on_forward_task_done_logs_warning_on_exception(caplog):
    """A finished task that raised an exception logs a warning."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    task = MagicMock()
    task.cancelled.return_value = False
    task.exception.return_value = RuntimeError("task failed")
    affinity._forward_tasks.add(task)  # pylint: disable=protected-access

    with caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"):
        affinity._on_forward_task_done(task)  # pylint: disable=protected-access

    assert task not in affinity._forward_tasks  # pylint: disable=protected-access
    assert any("Forwarded request task failed" in rec.getMessage() for rec in caplog.records)


def test_on_forward_task_done_no_warning_when_no_exception():
    """A finished task without an exception produces no warning."""
    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()

    task = MagicMock()
    task.cancelled.return_value = False
    task.exception.return_value = None
    affinity._forward_tasks.add(task)  # pylint: disable=protected-access

    # Should not raise and no warning logged.
    affinity._on_forward_task_done(task)  # pylint: disable=protected-access

    assert task not in affinity._forward_tasks  # pylint: disable=protected-access


# ---------------------------------------------------------------------------
# _dispatch_forwarded stale-envelope drop (age > mcpgateway_pool_rpc_forward_timeout)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_forwarded_drops_stale_envelope(caplog):
    """An envelope whose timestamp predates the forward timeout is discarded without execution."""
    import time

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    affinity._forward_semaphore = asyncio.Semaphore(8)  # pylint: disable=protected-access

    executed: list[str] = []

    async def _fake_http(request, _redis):
        executed.append("ran")

    affinity._execute_forwarded_http_request = _fake_http  # type: ignore[method-assign]

    # Craft an envelope that is already well past the timeout
    stale_request = {
        "mcp_session_id": "sess-stale-01",
        "timestamp": time.time() - 999.0,  # ~16 minutes ago — always stale
    }

    with (
        patch("mcpgateway.services.session_affinity.settings") as mock_settings,
        caplog.at_level("WARNING", logger="mcpgateway.services.session_affinity"),
    ):
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 30
        mock_settings.mcpgateway_affinity_session_lock_timeout = 5
        await affinity._dispatch_forwarded(  # pylint: disable=protected-access
            redis=MagicMock(),
            forward_type="http_forward",
            request=stale_request,
            response_channel="reply-stale",
            session_lock=None,
        )

    assert executed == [], "stale envelope must not be executed"
    assert any("Dropping stale" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_dispatch_forwarded_executes_fresh_envelope():
    """An envelope whose timestamp is within the forward timeout is executed normally."""
    import time

    # First-Party
    from mcpgateway.services.session_affinity import SessionAffinity

    affinity = SessionAffinity()
    affinity._forward_semaphore = asyncio.Semaphore(8)  # pylint: disable=protected-access

    executed: list[str] = []

    async def _fake_http(request, _redis):
        executed.append("ran")

    affinity._execute_forwarded_http_request = _fake_http  # type: ignore[method-assign]

    fresh_request = {
        "mcp_session_id": "sess-fresh-01",
        "timestamp": time.time(),  # just now
    }

    with patch("mcpgateway.services.session_affinity.settings") as mock_settings:
        mock_settings.mcpgateway_pool_rpc_forward_timeout = 30
        mock_settings.mcpgateway_affinity_session_lock_timeout = 5
        await affinity._dispatch_forwarded(  # pylint: disable=protected-access
            redis=MagicMock(),
            forward_type="http_forward",
            request=fresh_request,
            response_channel="reply-fresh",
            session_lock=None,
        )

    assert executed == ["ran"], "fresh envelope must be executed"
