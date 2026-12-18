# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_reachability.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the A2A reachability observation writer.
"""

# Standard
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# Third-Party
import httpx
import pytest

# First-Party
from mcpgateway.services.a2a_reachability import apply_observation, is_transport_failure, observation_for, OBSERVATION_LOCK_TIMEOUT_MS, record_a2a_reachability


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ConnectError("refused"), True),
        (httpx.ConnectTimeout("slow connect"), True),
        (httpx.ReadTimeout("slow"), True),
        (asyncio.TimeoutError(), True),
        (ValueError("Out of range float values are not JSON compliant"), False),
        (RuntimeError("boom"), False),
        (httpx.LocalProtocolError("Illegal header value"), False),
        (httpx.UnsupportedProtocol("Request URL is missing an 'http://' or 'https://' protocol."), False),
        (httpx.RemoteProtocolError("Server disconnected"), False),
        (httpx.ReadError("connection reset"), False),
        (httpx.WriteError("broken pipe"), False),
        (httpx.ProxyError("proxy refused"), False),
    ],
)
def test_is_transport_failure(error, expected):
    """Only a failed connection or a timeout shows that the agent did not answer."""
    assert is_transport_failure(error) is expected


@pytest.mark.parametrize(("error", "expected"), [(None, True), (httpx.ConnectError("refused"), False), (ValueError("bad"), None), (httpx.RemoteProtocolError("x"), None)])
def test_observation_for(error, expected):
    """An answer is reachable, a connection failure is unreachable, and anything else is no observation."""
    assert observation_for(error) is expected


def test_apply_observation_sets_both_fields():
    """The writer sets reachable and last_seen together."""
    row = SimpleNamespace(reachable=None, last_seen=None)
    assert apply_observation(row, True) is True
    assert row.reachable is True
    assert row.last_seen is not None


def test_apply_observation_ignores_none():
    """No observation changes nothing."""
    row = SimpleNamespace(reachable=True, last_seen=None)
    assert apply_observation(row, None) is False
    assert row.last_seen is None


def test_apply_observation_does_not_let_an_older_observation_win():
    """Concurrent calls can commit in reverse order. The newer observation stays, including with a naive stored time."""
    newer = datetime.now(timezone.utc)
    row = SimpleNamespace(reachable=False, last_seen=newer.replace(tzinfo=None))
    assert apply_observation(row, True, newer - timedelta(seconds=5)) is False
    assert row.reachable is False
    assert apply_observation(row, True, newer + timedelta(seconds=5)) is True
    assert row.reachable is True


def _session(agent):
    """Return a patched fresh_db_session whose session returns ``agent`` for both the plain read and the locked read."""
    db = MagicMock()
    db.get.return_value = agent
    return (
        db,
        patch("mcpgateway.services.a2a_reachability.fresh_db_session", return_value=MagicMock(__enter__=MagicMock(return_value=db), __exit__=MagicMock(return_value=False))),
        patch("mcpgateway.services.a2a_reachability.get_for_update", return_value=agent),
    )


def test_record_updates_an_enabled_agent_with_a_bounded_lock_wait():
    """An enabled agent gets the observation, the lock wait is bounded, and the session commits."""
    agent = SimpleNamespace(enabled=True, reachable=None, last_seen=None)
    db, session, lookup = _session(agent)
    with session, lookup as get_for_update:
        record_a2a_reachability("a1", False)
    assert agent.reachable is False
    assert agent.last_seen is not None
    assert get_for_update.call_args.kwargs["lock_timeout_ms"] == OBSERVATION_LOCK_TIMEOUT_MS
    db.commit.assert_called_once()


def test_record_skips_a_disabled_agent():
    """A disabled agent stays unobserved."""
    agent = SimpleNamespace(enabled=False, reachable=None, last_seen=None)
    db, session, lookup = _session(agent)
    with session, lookup:
        record_a2a_reachability("a1", True)
    assert agent.reachable is None
    db.commit.assert_not_called()


def test_record_skips_the_lock_and_the_write_when_the_state_is_current():
    """The same state seen a moment ago needs no row lock and no write."""
    agent = SimpleNamespace(enabled=True, reachable=True, last_seen=datetime.now(timezone.utc) - timedelta(seconds=3))
    db, session, lookup = _session(agent)
    with session, lookup as get_for_update:
        record_a2a_reachability("a1", True)
    get_for_update.assert_not_called()
    db.commit.assert_not_called()


def test_record_writes_again_when_the_state_changes_or_goes_stale():
    """A different state, or the same state seen a while ago, is written."""
    for reachable, age in ((False, 3), (True, 120)):
        agent = SimpleNamespace(enabled=True, reachable=True, last_seen=datetime.now(timezone.utc) - timedelta(seconds=age))
        db, session, lookup = _session(agent)
        with session, lookup:
            record_a2a_reachability("a1", reachable)
        assert agent.reachable is reachable
        db.commit.assert_called_once()


def test_record_without_an_observation_writes_nothing():
    """None means the call showed nothing about the agent."""
    with patch("mcpgateway.services.a2a_reachability.fresh_db_session") as session:
        record_a2a_reachability("a1", None)
        session.assert_not_called()


def test_record_ignores_a_missing_agent_id_and_a_storage_failure():
    """No agent id means no write, and a database error never reaches the caller."""
    with patch("mcpgateway.services.a2a_reachability.fresh_db_session") as session:
        record_a2a_reachability(None, True)
        session.assert_not_called()
        session.side_effect = Exception("db down")
        record_a2a_reachability("a1", True)
