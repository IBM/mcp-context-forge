# -*- coding: utf-8 -*-
# pylint: disable=no-member
"""Location: ./mcpgateway/alembic/versions/e8b4d2f6a9c1_add_unique_constraint_a2a_task_events.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Add a unique constraint on (a2a_agent_id, task_id, sequence) for a2a_task_events.

Revision ID: e8b4d2f6a9c1
Revises: d7a3c5e9b1f4
"""

# Standard
from typing import Sequence, Union

# Third-Party
from alembic import op
import sqlalchemy as sa

revision: str = "e8b4d2f6a9c1"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "d7a3c5e9b1f4"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "a2a_task_events"
_CONSTRAINT = "uq_a2a_task_events_agent_task_seq"


def upgrade() -> None:
    """Add the unique constraint on (a2a_agent_id, task_id, sequence) when missing."""
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        return
    existing = {uc["name"] for uc in inspector.get_unique_constraints(_TABLE)}
    if _CONSTRAINT not in existing:
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.create_unique_constraint(_CONSTRAINT, ["a2a_agent_id", "task_id", "sequence"])


def downgrade() -> None:
    """Drop the unique constraint on (a2a_agent_id, task_id, sequence) when present."""
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        return
    existing = {uc["name"] for uc in inspector.get_unique_constraints(_TABLE)}
    if _CONSTRAINT in existing:
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.drop_constraint(_CONSTRAINT, type_="unique")
