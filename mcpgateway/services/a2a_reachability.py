# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/a2a_reachability.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Record what a call to an A2A agent shows about the agent's reachability.

An agent that answers is reachable, whatever the answer says. A transport failure
marks the agent unreachable. A failure before the gateway sends the request says
nothing about the agent, so it records no observation.
"""

# Standard
import asyncio
from datetime import datetime
import logging
from typing import Optional

# Third-Party
import httpx

# First-Party
from mcpgateway.db import A2AAgent as DbA2AAgent
from mcpgateway.db import fresh_db_session, get_for_update, utc_now

logger = logging.getLogger(__name__)


def is_transport_failure(error: BaseException) -> bool:
    """Tell whether an error from an outbound call shows that the agent did not answer.

    Args:
        error: Exception raised while the gateway sent a request to an agent.

    Returns:
        True for a connection failure or a timeout. False for an error raised before
        the gateway sent the request, such as a serialization error, a malformed
        header (``httpx.LocalProtocolError``), or an unsupported URL scheme.

    Examples:
        >>> import httpx
        >>> is_transport_failure(httpx.ConnectError("refused"))
        True
        >>> is_transport_failure(asyncio.TimeoutError())
        True
        >>> is_transport_failure(ValueError("Out of range float values are not JSON compliant"))
        False
        >>> is_transport_failure(httpx.LocalProtocolError("Illegal header value"))
        False
    """
    if isinstance(error, (httpx.LocalProtocolError, httpx.UnsupportedProtocol)):
        return False
    return isinstance(error, (httpx.TransportError, asyncio.TimeoutError))


def apply_observation(agent: DbA2AAgent, reachable: bool, observed_at: Optional[datetime] = None) -> None:
    """Set the reachability fields of an agent row.

    Args:
        agent: Agent row to change.
        reachable: Result of the observation.
        observed_at: Time of the observation. Defaults to now.

    Examples:
        >>> from types import SimpleNamespace
        >>> row = SimpleNamespace(reachable=None, last_seen=None)
        >>> apply_observation(row, False)
        >>> row.reachable, row.last_seen is not None
        (False, True)
    """
    agent.reachable = reachable
    agent.last_seen = observed_at or utc_now()


def record_a2a_reachability(agent_id: Optional[str], reachable: bool) -> None:
    """Store an observation for an enabled agent in a short separate session.

    A failure to store the observation never fails the call that made it.

    Args:
        agent_id: ID of the agent the call reached or failed to reach.
        reachable: Result of the observation.
    """
    if not agent_id:
        return
    try:
        with fresh_db_session() as db:
            agent = get_for_update(db, DbA2AAgent, agent_id)
            if agent and getattr(agent, "enabled", False):
                apply_observation(agent, reachable)
                db.commit()
    except Exception as error:
        logger.warning("Failed to record reachability for A2A agent '%s': %s", agent_id, error)
