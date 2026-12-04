# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_reachability.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the A2A reachability observation writer.
"""

# Standard
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# Third-Party
import httpx
import pytest

# First-Party
from mcpgateway.services.a2a_reachability import apply_observation, is_transport_failure, record_a2a_reachability


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ConnectError("refused"), True),
        (httpx.ReadTimeout("slow"), True),
        (asyncio.TimeoutError(), True),
        (ValueError("Out of range float values are not JSON compliant"), False),
        (RuntimeError("boom"), False),
        (httpx.LocalProtocolError("Illegal header value"), False),
        (httpx.UnsupportedProtocol("Request URL is missing an 'http://' or 'https://' protocol."), False),
    ],
)
def test_is_transport_failure(error, expected):
    """Only a connection failure or a timeout shows that the agent did not answer."""
    assert is_transport_failure(error) is expected


def test_apply_observation_sets_both_fields():
    """The writer sets reachable and last_seen together."""
    row = SimpleNamespace(reachable=None, last_seen=None)
    apply_observation(row, True)
    assert row.reachable is True
    assert row.last_seen is not None


def _session(agent):
    """Return a patched fresh_db_session yielding a session, and a patched get_for_update returning ``agent``."""
    db = MagicMock()
    return (
        db,
        patch("mcpgateway.services.a2a_reachability.fresh_db_session", return_value=MagicMock(__enter__=MagicMock(return_value=db), __exit__=MagicMock(return_value=False))),
        patch("mcpgateway.services.a2a_reachability.get_for_update", return_value=agent),
    )


def test_record_updates_an_enabled_agent():
    """An enabled agent gets the observation and the session commits."""
    agent = SimpleNamespace(enabled=True, reachable=None, last_seen=None)
    db, session, lookup = _session(agent)
    with session, lookup:
        record_a2a_reachability("a1", False)
    assert agent.reachable is False
    assert agent.last_seen is not None
    db.commit.assert_called_once()


def test_record_skips_a_disabled_agent():
    """A disabled agent stays unobserved."""
    agent = SimpleNamespace(enabled=False, reachable=None, last_seen=None)
    db, session, lookup = _session(agent)
    with session, lookup:
        record_a2a_reachability("a1", True)
    assert agent.reachable is None
    db.commit.assert_not_called()


def test_record_ignores_a_missing_agent_id_and_a_storage_failure():
    """No agent id means no write, and a database error never reaches the caller."""
    with patch("mcpgateway.services.a2a_reachability.fresh_db_session") as session:
        record_a2a_reachability(None, True)
        session.assert_not_called()
        session.side_effect = Exception("db down")
        record_a2a_reachability("a1", True)
