# -*- coding: utf-8 -*-
# pylint: disable=no-member
"""Location: ./mcpgateway/alembic/versions/c3e5a7b9d1f2_add_last_seen_to_a2a_agents.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Add last_seen to a2a_agents and clear stored reachability.

Revision ID: c3e5a7b9d1f2
Revises: 8edbbca3e19d

NULL in reachable means the gateway made no observation. Every existing value
came from a column default, not from an observation, so the upgrade clears them.
"""

# Standard
from typing import Sequence, Union

# Third-Party
from alembic import op
import sqlalchemy as sa

revision: str = "c3e5a7b9d1f2"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "8edbbca3e19d"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add last_seen, make reachable nullable, and clear every reachable value that has no observation time.

    Each change runs only when the schema lacks it, so a rerun after a partial failure finishes the work.
    The final UPDATE clears only rows with no last_seen. The gateway sets both fields together, so a row
    with last_seen came from an observation and keeps its value.
    """
    inspector = sa.inspect(op.get_bind())
    if "a2a_agents" not in inspector.get_table_names():
        return
    columns = {column["name"]: column for column in inspector.get_columns("a2a_agents")}
    needs_last_seen = "last_seen" not in columns
    needs_nullable = not columns["reachable"]["nullable"]
    if needs_last_seen or needs_nullable:
        with op.batch_alter_table("a2a_agents") as batch_op:
            if needs_last_seen:
                batch_op.add_column(sa.Column("last_seen", sa.DateTime(timezone=True), nullable=True))
            if needs_nullable:
                batch_op.alter_column("reachable", existing_type=sa.Boolean(), nullable=True, server_default=None)
    op.execute(sa.text("UPDATE a2a_agents SET reachable = NULL WHERE reachable IS NOT NULL AND last_seen IS NULL"))


def downgrade() -> None:
    """Drop last_seen and restore the NOT NULL constraint and the default of reachable."""
    inspector = sa.inspect(op.get_bind())
    if "a2a_agents" not in inspector.get_table_names():
        return
    if "last_seen" not in [column["name"] for column in inspector.get_columns("a2a_agents")]:
        return
    op.execute(sa.text("UPDATE a2a_agents SET reachable = :value WHERE reachable IS NULL").bindparams(value=True))
    with op.batch_alter_table("a2a_agents") as batch_op:
        batch_op.alter_column("reachable", existing_type=sa.Boolean(), nullable=False, server_default="1")
        batch_op.drop_column("last_seen")
