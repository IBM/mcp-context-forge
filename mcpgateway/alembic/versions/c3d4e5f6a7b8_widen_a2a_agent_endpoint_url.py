# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/alembic/versions/c3d4e5f6a7b8_widen_a2a_agent_endpoint_url.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Widen a2a_agents.endpoint_url and tools.url to the length the A2A URL validator accepts.

The gateway copies an agent endpoint into the url of the tool it creates for the agent,
so both columns need the same length.

Revision ID: c3d4e5f6a7b8
Revises: c3e5a7b9d1f2
"""

# Third-Party
from alembic import op
import sqlalchemy as sa

revision = "c3d4e5f6a7b8"  # pragma: allowlist secret
down_revision = "c3e5a7b9d1f2"  # pragma: allowlist secret
branch_labels = None
depends_on = None

OLD_LENGTH = 767
NEW_LENGTH = 2048
# (table, column, nullable)
COLUMNS = (("a2a_agents", "endpoint_url", False), ("tools", "url", True))


def _column_length(inspector: sa.Inspector, table: str, column_name: str):
    """Return the current length of a column, or None when it is missing or not a sized string."""
    for column in inspector.get_columns(table):
        if column["name"] == column_name:
            return getattr(column["type"], "length", None)
    return None


def _resize(table: str, column_name: str, nullable: bool, *, widen: bool) -> None:
    """Change one column to the new or the old length. Skip it when it is missing or already right."""
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return
    length = _column_length(inspector, table, column_name)
    if length is None or (length >= NEW_LENGTH if widen else length <= OLD_LENGTH):
        return
    with op.batch_alter_table(table) as batch:
        batch.alter_column(column_name, type_=sa.String(NEW_LENGTH if widen else OLD_LENGTH), existing_type=sa.String(length), existing_nullable=nullable)


def upgrade() -> None:
    """Widen the columns so a URL that passes validation also fits them."""
    for table, column_name, nullable in COLUMNS:
        _resize(table, column_name, nullable, widen=True)


def downgrade() -> None:
    """Restore the old length.

    Narrowing fails on PostgreSQL when a row holds more than 767 characters. Keep the widening in that case.
    """
    for table, column_name, nullable in COLUMNS:
        _resize(table, column_name, nullable, widen=False)
