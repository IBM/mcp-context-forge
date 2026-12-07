# -*- coding: utf-8 -*-
# pylint: disable=no-member
"""Location: ./mcpgateway/alembic/versions/d7a3c5e9b1f4_add_owner_email_to_a2a_tasks.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Add the creating caller to the A2A tasks.

Revision ID: d7a3c5e9b1f4
Revises: 8edbbca3e19d

``a2a_tasks.owner_email`` holds the caller whose call created the task. A task row from before
the column has no owner, so only the agent owner, a team owner and a platform admin read it.
"""

# Standard
from typing import Sequence, Union

# Third-Party
from alembic import op
import sqlalchemy as sa

revision: str = "d7a3c5e9b1f4"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "8edbbca3e19d"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "ix_a2a_tasks_owner_email"


def upgrade() -> None:
    """Add the owner column and its index when they are missing."""
    inspector = sa.inspect(op.get_bind())
    if "a2a_tasks" not in inspector.get_table_names():
        return
    if "owner_email" not in [column["name"] for column in inspector.get_columns("a2a_tasks")]:
        with op.batch_alter_table("a2a_tasks") as batch_op:
            batch_op.add_column(sa.Column("owner_email", sa.String(255), nullable=True))
    if _INDEX not in [index["name"] for index in sa.inspect(op.get_bind()).get_indexes("a2a_tasks")]:
        op.create_index(_INDEX, "a2a_tasks", ["owner_email"])


def downgrade() -> None:
    """Drop the owner index and column when they exist."""
    inspector = sa.inspect(op.get_bind())
    if "a2a_tasks" not in inspector.get_table_names():
        return
    if _INDEX in [index["name"] for index in inspector.get_indexes("a2a_tasks")]:
        op.drop_index(_INDEX, table_name="a2a_tasks")
    if "owner_email" in [column["name"] for column in sa.inspect(op.get_bind()).get_columns("a2a_tasks")]:
        with op.batch_alter_table("a2a_tasks") as batch_op:
            batch_op.drop_column("owner_email")
