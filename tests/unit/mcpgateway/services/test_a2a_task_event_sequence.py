# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_task_event_sequence.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0
"""

# Standard
from unittest.mock import MagicMock

# Third-Party
import pytest
from sqlalchemy.exc import IntegrityError

# First-Party
from mcpgateway.db import A2ATaskEvent
from mcpgateway.services.a2a_service import A2AAgentService


def test_a2a_task_event_has_unique_constraint_on_agent_task_sequence() -> None:
    """A2ATaskEvent defines a unique constraint on (a2a_agent_id, task_id, sequence)."""
    constraints = {c.name: [col.name for col in c.columns] for c in A2ATaskEvent.__table__.constraints if getattr(c, "name", None)}
    assert constraints.get("uq_a2a_task_events_agent_task_seq") == ["a2a_agent_id", "task_id", "sequence"]


def test_record_task_event_retries_on_integrity_error() -> None:
    """_record_task_event rolls back and retries with the next sequence after a collision."""
    db = MagicMock()
    db.query.return_value.filter.return_value.scalar.side_effect = [2, 3]
    db.commit.side_effect = [IntegrityError("stmt", "params", Exception("dup")), None]

    A2AAgentService._record_task_event(db, "agent-1", "task-1", "status", {"state": "working"})

    assert db.rollback.call_count == 1
    assert db.commit.call_count == 2
    assert [call.args[0].sequence for call in db.add.call_args_list] == [3, 4]


def test_record_task_event_reraises_after_exhausting_retries() -> None:
    """_record_task_event re-raises IntegrityError after exhausting retry attempts."""
    db = MagicMock()
    db.query.return_value.filter.return_value.scalar.return_value = 1
    db.commit.side_effect = IntegrityError("stmt", "params", Exception("dup"))

    with pytest.raises(IntegrityError):
        A2AAgentService._record_task_event(db, "agent-1", "task-1", "status", {"state": "working"})

    assert db.rollback.call_count == 5
    assert db.commit.call_count == 5
