# -*- coding: utf-8 -*-
# pylint: disable=no-member
"""Location: ./mcpgateway/alembic/versions/d7a2fb050215_add_body_argument_to_tools.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Add body_argument to tools.

Revision ID: d7a2fb050215
Revises: c4e8a1d7f2b9

The column names the argument of a REST tool whose value is the whole JSON request
body, for example an array. NULL means the tool builds its body from its arguments.

The downgrade drops the column. Older code sends every argument as one JSON object,
so it sends a wrong body for these tools. The downgrade first disables each tool that
has a body argument. An operator re-enables those tools after a change to their input.
"""

# Standard
from typing import Sequence, Union

# Third-Party
from alembic import op
import sqlalchemy as sa

revision: str = "d7a2fb050215"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "c4e8a1d7f2b9"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the nullable body_argument column when it is missing."""
    inspector = sa.inspect(op.get_bind())
    if "tools" not in inspector.get_table_names():
        return
    columns = [column["name"] for column in inspector.get_columns("tools")]
    if "body_argument" in columns:
        return
    op.add_column("tools", sa.Column("body_argument", sa.String(255), nullable=True))


def downgrade() -> None:
    """Disable tools that have a body argument, then drop the body_argument column when it exists."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "tools" not in inspector.get_table_names():
        return
    columns = [column["name"] for column in inspector.get_columns("tools")]
    if "body_argument" not in columns:
        return
    tools = sa.table("tools", sa.column("body_argument", sa.String), sa.column("enabled", sa.Boolean))
    bind.execute(sa.update(tools).where(tools.c.body_argument.isnot(None)).values(enabled=False))
    with op.batch_alter_table("tools") as batch:
        batch.drop_column("body_argument")
