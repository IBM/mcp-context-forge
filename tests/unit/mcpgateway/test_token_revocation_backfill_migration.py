# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_token_revocation_backfill_migration.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Check the migration that revokes API tokens deactivated before deactivation recorded a revocation.
"""

# Standard
from datetime import datetime, timezone
import importlib
from pathlib import Path

# Third-Party
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import sqlalchemy as sa

EXPIRES = datetime(2030, 1, 1, tzinfo=timezone.utc)
ALEMBIC_INI = Path(__file__).resolve().parents[3] / "mcpgateway" / "alembic.ini"
REVISION = "8edbbca3e19d"  # pragma: allowlist secret


def _tables(metadata: sa.MetaData) -> tuple[sa.Table, sa.Table]:
    """Define the two tables the migration reads and writes.

    Args:
        metadata: Metadata that owns the tables.

    Returns:
        The token table and the revocation table.
    """
    tokens = sa.Table(
        "email_api_tokens",
        metadata,
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("jti", sa.String()),
        sa.Column("user_email", sa.String()),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("is_active", sa.Boolean()),
    )
    revocations = sa.Table(
        "token_revocations",
        metadata,
        sa.Column("jti", sa.String(), primary_key=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_by", sa.String(), nullable=False),
        sa.Column("reason", sa.String()),
        sa.Column("token_expiry", sa.DateTime(timezone=True)),
    )
    return tokens, revocations


def test_backfill_revokes_only_inactive_tokens_without_a_row():
    """Inactive tokens gain a revocation row. Active tokens and existing rows are untouched. Reruns are safe."""
    migration = importlib.import_module("mcpgateway.alembic.versions.8edbbca3e19d_backfill_revocations_for_inactive_api_tokens")
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    tokens, revocations = _tables(metadata)
    metadata.create_all(engine)

    with engine.begin() as connection:
        connection.execute(
            tokens.insert(),
            [
                {"id": "1", "jti": "legacy-inactive", "user_email": "a@example.com", "expires_at": EXPIRES, "is_active": False},
                {"id": "2", "jti": "already-revoked", "user_email": "b@example.com", "expires_at": EXPIRES, "is_active": False},
                {"id": "3", "jti": "active", "user_email": "c@example.com", "expires_at": EXPIRES, "is_active": True},
            ],
        )
        connection.execute(revocations.insert().values(jti="already-revoked", revoked_at=datetime(2026, 1, 1, tzinfo=timezone.utc), revoked_by="admin@example.com", reason="manual", token_expiry=None))

        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()

        rows = {row.jti: row for row in connection.execute(sa.select(revocations))}
        assert set(rows) == {"legacy-inactive", "already-revoked"}
        assert rows["legacy-inactive"].revoked_by == "a@example.com"
        assert rows["legacy-inactive"].reason == migration.REASON
        assert rows["legacy-inactive"].token_expiry is not None
        assert rows["already-revoked"].reason == "manual"
        assert rows["already-revoked"].revoked_by == "admin@example.com"

        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
        assert len(connection.execute(sa.select(revocations.c.jti)).all()) == 2
    engine.dispose()


def test_backfill_skips_missing_tables():
    """A database without the token tables is left alone."""
    migration = importlib.import_module("mcpgateway.alembic.versions.8edbbca3e19d_backfill_revocations_for_inactive_api_tokens")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        assert sa.inspect(connection).get_table_names() == []
    engine.dispose()


def test_backfill_is_in_a_single_alembic_chain():
    """The revision extends the chain and does not fork it."""
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    assert len(script.get_heads()) == 1
    assert REVISION in {revision.revision for revision in script.walk_revisions()}
