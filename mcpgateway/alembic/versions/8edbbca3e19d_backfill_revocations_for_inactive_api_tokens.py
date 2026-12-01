# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/alembic/versions/8edbbca3e19d_backfill_revocations_for_inactive_api_tokens.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Backfill token revocations for API tokens that were deactivated before deactivation revoked the JTI.

Revision ID: 8edbbca3e19d
Revises: b9d2f4a6c8e1

Before this change, ``PUT /tokens/{token_id}`` with ``is_active=false`` only cleared ``is_active``.
It did not add a ``token_revocations`` row, so the bearer for that token kept working.
This migration adds the missing row for every inactive token. Tokens that already have a
revocation row are skipped, so it is safe to run more than once.
"""

# Standard
from datetime import datetime, timezone
from typing import Sequence, Union

# Third-Party
from alembic import op
import sqlalchemy as sa

revision: str = "8edbbca3e19d"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "b9d2f4a6c8e1"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

REASON = "Backfill: token deactivated before deactivation revoked the JTI"


def upgrade() -> None:
    """Add a revocation row for each inactive API token that has none."""
    tables = sa.inspect(op.get_bind()).get_table_names()
    if "email_api_tokens" not in tables or "token_revocations" not in tables:
        return

    tokens = sa.table(
        "email_api_tokens",
        sa.column("jti", sa.String),
        sa.column("user_email", sa.String),
        sa.column("expires_at", sa.DateTime(timezone=True)),
        sa.column("is_active", sa.Boolean),
    )
    revocations = sa.table(
        "token_revocations",
        sa.column("jti", sa.String),
        sa.column("revoked_at", sa.DateTime(timezone=True)),
        sa.column("revoked_by", sa.String),
        sa.column("reason", sa.String),
        sa.column("token_expiry", sa.DateTime(timezone=True)),
    )

    missing = sa.select(
        tokens.c.jti,
        sa.literal(datetime.now(timezone.utc), sa.DateTime(timezone=True)),
        tokens.c.user_email,
        sa.literal(REASON, sa.String),
        tokens.c.expires_at,
    ).where(tokens.c.is_active.is_(False), tokens.c.jti.not_in(sa.select(revocations.c.jti)))

    op.execute(revocations.insert().from_select(["jti", "revoked_at", "revoked_by", "reason", "token_expiry"], missing))


def downgrade() -> None:
    """Keep the backfilled revocations.

    Removing them would let the bearers of deactivated tokens authenticate again.
    """
