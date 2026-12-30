# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/a2a_reachability.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Record what a call to an A2A agent shows about the agent's reachability.

An agent that answers is reachable, whatever the answer says. A connection failure
or a timeout marks the agent unreachable. Any other failure says nothing certain
about the agent, so it records no observation. That covers a failure before the
gateway sends the request, and a failure after the agent began to answer.
"""

# Standard
import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Optional

# Third-Party
import httpx

# First-Party
from mcpgateway.db import A2AAgent as DbA2AAgent
from mcpgateway.db import fresh_db_session, get_for_update, utc_now

logger = logging.getLogger(__name__)

# A repeated observation of the same state inside this window needs no write.
OBSERVATION_REFRESH_INTERVAL = timedelta(seconds=30)
# The write path never waits for a row lock longer than this.
OBSERVATION_LOCK_TIMEOUT_MS = 250


def is_transport_failure(error: BaseException) -> bool:
    """Tell whether an error from an outbound call shows that the agent did not answer.

    Args:
        error: Exception raised while the gateway sent a request to an agent.

    Returns:
        True for a failed connection or a timeout. False for every other error,
        including an error raised before the gateway sent the request (a
        serialization error, a malformed header, an unsupported URL scheme) and an
        error after the agent began to answer (a protocol or read error).

    Examples:
        >>> import httpx
        >>> is_transport_failure(httpx.ConnectError("refused"))
        True
        >>> is_transport_failure(httpx.ReadTimeout("slow"))
        True
        >>> is_transport_failure(asyncio.TimeoutError())
        True
        >>> is_transport_failure(ValueError("Out of range float values are not JSON compliant"))
        False
        >>> is_transport_failure(httpx.LocalProtocolError("Illegal header value"))
        False
        >>> is_transport_failure(httpx.RemoteProtocolError("Server disconnected"))
        False
    """
    return isinstance(error, (httpx.ConnectError, httpx.TimeoutException, asyncio.TimeoutError))


def observation_for(error: Optional[BaseException] = None) -> Optional[bool]:
    """Return the reachability a finished call shows.

    Args:
        error: The exception the call raised, or None when the agent answered.

    Returns:
        True when the agent answered, False for a connection failure or a timeout,
        and None when the call shows nothing about the agent.

    Examples:
        >>> import httpx
        >>> observation_for(), observation_for(httpx.ConnectError("refused")), observation_for(ValueError("bad"))
        (True, False, None)
    """
    if error is None:
        return True
    return False if is_transport_failure(error) else None


def _as_utc(moment: datetime) -> datetime:
    """Return the moment as an aware UTC datetime. The database may return a naive value."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def apply_observation(agent: DbA2AAgent, reachable: Optional[bool], observed_at: Optional[datetime] = None) -> bool:
    """Set the reachability fields of an agent row.

    An observation older than the stored ``last_seen`` does not overwrite it, because
    concurrent calls can commit in the reverse order of their observation times.

    Args:
        agent: Agent row to change.
        reachable: Result of the observation. None means no observation and changes nothing.
        observed_at: Time of the observation. Defaults to now.

    Returns:
        True when the row changed.

    Examples:
        >>> from datetime import datetime, timedelta, timezone
        >>> from types import SimpleNamespace
        >>> row = SimpleNamespace(reachable=None, last_seen=None)
        >>> apply_observation(row, False)
        True
        >>> row.reachable, row.last_seen is not None
        (False, True)
        >>> apply_observation(row, True, datetime.now(timezone.utc) - timedelta(hours=1))
        False
        >>> row.reachable
        False
        >>> apply_observation(row, None)
        False
    """
    if reachable is None:
        return False
    moment = observed_at or utc_now()
    if agent.last_seen is not None and _as_utc(agent.last_seen) > _as_utc(moment):
        return False
    agent.reachable = reachable
    agent.last_seen = moment
    return True


def _is_current(agent: DbA2AAgent, reachable: bool) -> bool:
    """Tell whether the stored observation already says the same thing, recently."""
    return agent.reachable is reachable and agent.last_seen is not None and utc_now() - _as_utc(agent.last_seen) < OBSERVATION_REFRESH_INTERVAL


def record_a2a_reachability(agent_id: Optional[str], reachable: Optional[bool], observed_at: Optional[datetime] = None) -> None:
    """Store an observation for an enabled agent in a short separate session.

    The tool call paths use this writer. They cannot share the ``last_interaction`` write of
    ``invoke_agent``, because that write belongs to the A2A API path and runs after its metrics.

    The writer reads the row without a lock first and returns when the stored state already
    matches and is recent. Otherwise it takes the row lock for at most
    ``OBSERVATION_LOCK_TIMEOUT_MS`` milliseconds. A call never waits long for an observation.
    A failure to store the observation never fails the call that made it.

    Args:
        agent_id: ID of the agent the call reached or failed to reach.
        reachable: Result of the observation. None means no observation and writes nothing.
        observed_at: Time of the observation. Defaults to the time of the write.
    """
    if not agent_id or reachable is None:
        return
    observed_at = observed_at or utc_now()
    try:
        with fresh_db_session() as db:
            current = db.get(DbA2AAgent, agent_id)
            if current is None or not getattr(current, "enabled", False) or _is_current(current, reachable):
                return
            agent = get_for_update(db, DbA2AAgent, agent_id, lock_timeout_ms=OBSERVATION_LOCK_TIMEOUT_MS)
            if agent and getattr(agent, "enabled", False) and apply_observation(agent, reachable, observed_at):
                db.commit()
    except Exception as error:
        logger.warning("Failed to record reachability for A2A agent '%s': %s", agent_id, error)
