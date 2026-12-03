# -*- coding: utf-8 -*-
# pylint: disable=no-member
"""Location: ./mcpgateway/alembic/versions/c4e8a1d7f2b9_add_card_status_and_drift_flags_to_a2a.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Add card status and drift flags to the A2A tables.

Revision ID: c4e8a1d7f2b9
Revises: b9d2f4a6c8e1

``a2a_agent_cards.status`` is ``applied``, ``pending``, ``rejected`` or ``superseded``.
Existing rows are ``applied``. ``a2a_agents.drifted`` marks an agent whose remote card
differs from the card it runs on. ``a2a_agents.unverified`` marks an agent saved with a
credential that no card fetch has checked.
"""

# Standard
from typing import Sequence, Union

# Third-Party
from alembic import op
import sqlalchemy as sa

revision: str = "c4e8a1d7f2b9"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "b9d2f4a6c8e1"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> list[str]:
    """Return the column names of a table.

    Args:
        table: Table name.

    Returns:
        Column names, or an empty list when the table does not exist.
    """
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return []
    return [column["name"] for column in inspector.get_columns(table)]


_PENDING_INDEX = "uq_a2a_agent_cards_one_pending_public"
_PENDING_PREDICATE = "kind = 'public' AND status = 'pending'"


def _index_names(table: str) -> list[str]:
    """Return the index names of a table, or an empty list when the table does not exist.

    Args:
        table: Table name.

    Returns:
        Index names.
    """
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return []
    return [index["name"] for index in inspector.get_indexes(table)]


def upgrade() -> None:
    """Add the card status column, the pending-card index and the two agent flags when they are missing."""
    card_columns = _columns("a2a_agent_cards")
    if card_columns and "status" not in card_columns:
        with op.batch_alter_table("a2a_agent_cards") as batch_op:
            batch_op.add_column(sa.Column("status", sa.String(20), nullable=False, server_default="applied"))
    if card_columns and _PENDING_INDEX not in _index_names("a2a_agent_cards"):
        op.create_index(_PENDING_INDEX, "a2a_agent_cards", ["a2a_agent_id"], unique=True, postgresql_where=sa.text(_PENDING_PREDICATE), sqlite_where=sa.text(_PENDING_PREDICATE))
    agent_columns = _columns("a2a_agents")
    missing = [name for name in ("drifted", "unverified") if name not in agent_columns]
    if agent_columns and missing:
        with op.batch_alter_table("a2a_agents") as batch_op:
            for name in missing:
                batch_op.add_column(sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    """Drop the pending-card index, the card status column and the two agent flags when they exist.

    The previous code reads the highest version as current, so every card that is not applied is deleted first.
    """
    present = [name for name in ("drifted", "unverified") if name in _columns("a2a_agents")]
    if present:
        with op.batch_alter_table("a2a_agents") as batch_op:
            for name in present:
                batch_op.drop_column(name)
    if _PENDING_INDEX in _index_names("a2a_agent_cards"):
        op.drop_index(_PENDING_INDEX, table_name="a2a_agent_cards")
    if "status" in _columns("a2a_agent_cards"):
        op.execute(sa.text("DELETE FROM a2a_agent_cards WHERE status != 'applied'"))
        with op.batch_alter_table("a2a_agent_cards") as batch_op:
            batch_op.drop_column("status")
