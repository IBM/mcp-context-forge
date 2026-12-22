# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/alembic/versions/a9b8c7d6e5f4_widen_oauth_tokens_user_id.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

widen_oauth_tokens_user_id

Widen oauth_tokens.user_id to TEXT. OAuthManager._extract_user_id() falls back
to the provider client_id when a token response omits user identifiers, and
dynamic client registration can issue client IDs longer than 255 characters.

Revision ID: a9b8c7d6e5f4
Revises: d7a3c5e9b1f4
Create Date: 2026-12-22 05:30:00.000000
"""

# Standard
from typing import Sequence, Union

# Third-Party
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "a9b8c7d6e5f4"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "d7a3c5e9b1f4"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "oauth_tokens"


def _user_id_column(inspector) -> dict | None:
    """Return the reflected user_id column, or None when absent."""
    for column in inspector.get_columns(_TABLE):
        if column["name"] == "user_id":
            return column
    return None


def upgrade() -> None:
    """Change oauth_tokens.user_id from VARCHAR(255) to TEXT."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if _TABLE not in inspector.get_table_names():
        return

    column = _user_id_column(inspector)
    if column is None or isinstance(column["type"], sa.Text):
        return

    if bind.dialect.name.lower() == "sqlite":
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.alter_column("user_id", existing_type=sa.String(length=255), type_=sa.Text(), existing_nullable=False)
    else:
        op.alter_column(_TABLE, "user_id", existing_type=sa.String(length=255), type_=sa.Text(), existing_nullable=False)


def downgrade() -> None:
    """Restore oauth_tokens.user_id to VARCHAR(255)."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if _TABLE not in inspector.get_table_names():
        return

    column = _user_id_column(inspector)
    if column is None or not isinstance(column["type"], sa.Text):
        return

    long_values = bind.execute(sa.text(f"SELECT COUNT(*) FROM {_TABLE} WHERE LENGTH(user_id) > 255")).scalar_one()
    if long_values:
        raise RuntimeError(f"Cannot downgrade migration {revision}: {long_values} oauth_tokens row(s) have user_id longer than 255 characters; shorten or delete them before downgrading")

    if bind.dialect.name.lower() == "sqlite":
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.alter_column("user_id", existing_type=sa.Text(), type_=sa.String(length=255), existing_nullable=False)
    else:
        op.alter_column(_TABLE, "user_id", existing_type=sa.Text(), type_=sa.String(length=255), existing_nullable=False)
