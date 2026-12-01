# -*- coding: utf-8 -*-
# pylint: disable=no-member
"""Location: ./mcpgateway/alembic/versions/c3e5a7b9d1f2_add_last_seen_to_a2a_agents.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Add last_seen to a2a_agents and clear stored reachability.

Revision ID: c3e5a7b9d1f2
Revises: b9d2f4a6c8e1

NULL in reachable means the gateway made no observation. Every existing value
came from a column default, not from an observation, so the upgrade clears them.
"""

# Standard
from typing import Sequence, Union

# Third-Party
from alembic import op
import sqlalchemy as sa

revision: str = "c3e5a7b9d1f2"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "b9d2f4a6c8e1"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the nullable last_seen column and null every stored reachable value."""
    inspector = sa.inspect(op.get_bind())
    if "a2a_agents" not in inspector.get_table_names():
        return
    if "last_seen" in [column["name"] for column in inspector.get_columns("a2a_agents")]:
        return
    with op.batch_alter_table("a2a_agents") as batch_op:
        batch_op.add_column(sa.Column("last_seen", sa.DateTime(timezone=True), nullable=True))
        batch_op.alter_column("reachable", existing_type=sa.Boolean(), nullable=True, server_default=None)
    op.execute(sa.text("UPDATE a2a_agents SET reachable = NULL"))


def downgrade() -> None:
    """Drop last_seen and restore the NOT NULL constraint on reachable."""
    inspector = sa.inspect(op.get_bind())
    if "a2a_agents" not in inspector.get_table_names():
        return
    if "last_seen" not in [column["name"] for column in inspector.get_columns("a2a_agents")]:
        return
    op.execute(sa.text("UPDATE a2a_agents SET reachable = :value WHERE reachable IS NULL").bindparams(value=True))
    with op.batch_alter_table("a2a_agents") as batch_op:
        batch_op.alter_column("reachable", existing_type=sa.Boolean(), nullable=False)
        batch_op.drop_column("last_seen")
