# -*- coding: utf-8 -*-
# pylint: disable=no-member
"""Location: ./mcpgateway/alembic/versions/e5b7d9f1a3c6_add_auth_sensitive_to_a2a_tasks.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Add the withheld-content flag to the A2A tasks.

Revision ID: e5b7d9f1a3c6
Revises: d7a3c5e9b1f4

``a2a_tasks.auth_sensitive`` is true when the gateway withheld the content of at least one turn on the task.
A task row from before the column has the value false.
"""

# Standard
from typing import Sequence, Union

# Third-Party
from alembic import op
import sqlalchemy as sa

revision: str = "e5b7d9f1a3c6"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "d7a3c5e9b1f4"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the flag column when it is missing."""
    inspector = sa.inspect(op.get_bind())
    if "a2a_tasks" not in inspector.get_table_names():
        return
    if "auth_sensitive" in [column["name"] for column in inspector.get_columns("a2a_tasks")]:
        return
    with op.batch_alter_table("a2a_tasks") as batch_op:
        batch_op.add_column(sa.Column("auth_sensitive", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    """Drop the flag column when it exists."""
    inspector = sa.inspect(op.get_bind())
    if "a2a_tasks" not in inspector.get_table_names():
        return
    if "auth_sensitive" not in [column["name"] for column in inspector.get_columns("a2a_tasks")]:
        return
    with op.batch_alter_table("a2a_tasks") as batch_op:
        batch_op.drop_column("auth_sensitive")
