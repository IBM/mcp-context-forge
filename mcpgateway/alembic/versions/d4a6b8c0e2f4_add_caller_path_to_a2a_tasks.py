# -*- coding: utf-8 -*-
# pylint: disable=no-member
"""Location: ./mcpgateway/alembic/versions/d4a6b8c0e2f4_add_caller_path_to_a2a_tasks.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Add caller_path to a2a_tasks.

Revision ID: d4a6b8c0e2f4
Revises: c3e5a7b9d1f2

caller_path names the entry point of the call that created a task row. A row written
before this migration keeps NULL, which means the entry point is unknown.
"""

# Standard
from typing import Sequence, Union

# Third-Party
from alembic import op
import sqlalchemy as sa

revision: str = "d4a6b8c0e2f4"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "c3e5a7b9d1f2"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the nullable caller_path column when the table exists and lacks it."""
    inspector = sa.inspect(op.get_bind())
    if "a2a_tasks" not in inspector.get_table_names():
        return
    if "caller_path" in [column["name"] for column in inspector.get_columns("a2a_tasks")]:
        return
    with op.batch_alter_table("a2a_tasks") as batch_op:
        batch_op.add_column(sa.Column("caller_path", sa.String(length=20), nullable=True))


def downgrade() -> None:
    """Drop caller_path when the table has it."""
    inspector = sa.inspect(op.get_bind())
    if "a2a_tasks" not in inspector.get_table_names():
        return
    if "caller_path" not in [column["name"] for column in inspector.get_columns("a2a_tasks")]:
        return
    with op.batch_alter_table("a2a_tasks") as batch_op:
        batch_op.drop_column("caller_path")
