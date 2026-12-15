# -*- coding: utf-8 -*-
# pylint: disable=no-member
"""Location: ./mcpgateway/alembic/versions/b9d1f3a5c7e2_add_created_at_index_to_a2a_task_events.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Index the creation time of the A2A task events.

Revision ID: b9d1f3a5c7e2
Revises: d7a3c5e9b1f4

The retention pass of #7797 selects events older than a cutoff. Without this index, every batch scans the whole table.
"""

# Standard
from typing import Sequence, Union

# Third-Party
from alembic import op
import sqlalchemy as sa

revision: str = "b9d1f3a5c7e2"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "d7a3c5e9b1f4"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "ix_a2a_task_events_created_at"


def upgrade() -> None:
    """Create the index when the table exists and the index is missing."""
    inspector = sa.inspect(op.get_bind())
    if "a2a_task_events" not in inspector.get_table_names():
        return
    if _INDEX not in [index["name"] for index in inspector.get_indexes("a2a_task_events")]:
        op.create_index(_INDEX, "a2a_task_events", ["created_at"])


def downgrade() -> None:
    """Drop the index when it exists."""
    inspector = sa.inspect(op.get_bind())
    if "a2a_task_events" not in inspector.get_table_names():
        return
    if _INDEX in [index["name"] for index in inspector.get_indexes("a2a_task_events")]:
        op.drop_index(_INDEX, table_name="a2a_task_events")
