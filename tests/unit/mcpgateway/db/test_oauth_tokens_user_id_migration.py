# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/db/test_oauth_tokens_user_id_migration.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Regression tests for widening oauth_tokens.user_id to TEXT (issue #7991).

OAuthManager._extract_user_id() falls back to the provider client_id when the
token response has no user identifier. Dynamic client registration can issue
client IDs longer than 255 characters, so the VARCHAR(255) column rejected the
insert on PostgreSQL and OAuth sign-in failed.
"""

# Standard
import importlib
import inspect as pyinspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# Third-Party
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa
from sqlalchemy.pool import StaticPool

MODULE_NAME = "mcpgateway.alembic.versions.a9b8c7d6e5f4_widen_oauth_tokens_user_id"
REVISION = "a9b8c7d6e5f4"  # pragma: allowlist secret
DOWN_REVISION = "d7a3c5e9b1f4"  # pragma: allowlist secret
TABLE_NAME = "oauth_tokens"
LONG_CLIENT_ID = "ClickUp-" + ("x" * 285)
ALEMBIC_INI = Path(__file__).resolve().parents[4] / "mcpgateway" / "alembic.ini"


def test_alembic_has_a_single_head():
    """The migration follows the previous head, and the repository keeps one head that includes it."""
    module = importlib.import_module(MODULE_NAME)
    assert (module.revision, module.down_revision) == (REVISION, DOWN_REVISION)
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    heads = script.get_heads()
    assert len(heads) == 1
    assert REVISION in {revision.revision for revision in script.walk_revisions(base="base", head=heads[0])}


def _make_engine():
    """Return an in-memory SQLite engine that reuses one connection."""
    return sa.create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)


def _migration_context(conn):
    """Create an Alembic migration context for a live connection."""
    return MigrationContext.configure(conn, opts={"as_sql": False})


def _run_upgrade(conn) -> None:
    """Execute the migration upgrade on a connection."""
    ctx = _migration_context(conn)
    with Operations.context(ctx):
        module = importlib.import_module(MODULE_NAME)
        module.upgrade()


def _run_downgrade(conn) -> None:
    """Execute the migration downgrade on a connection."""
    ctx = _migration_context(conn)
    with Operations.context(ctx):
        module = importlib.import_module(MODULE_NAME)
        module.downgrade()


def _create_pre_migration_schema(conn, user_id_type: str = "VARCHAR(255)") -> None:
    """Create oauth_tokens with the given user_id column type."""
    conn.execute(sa.text("CREATE TABLE gateways (id VARCHAR(36) PRIMARY KEY)"))
    conn.execute(sa.text("CREATE TABLE email_users (email VARCHAR(255) PRIMARY KEY)"))
    conn.execute(
        sa.text(
            f"""
            CREATE TABLE oauth_tokens (
                id VARCHAR(36) PRIMARY KEY,
                gateway_id VARCHAR(36) NOT NULL,
                user_id {user_id_type} NOT NULL,
                app_user_email VARCHAR(255) NOT NULL,
                access_token TEXT NOT NULL,
                refresh_token TEXT,
                token_type VARCHAR(50),
                expires_at DATETIME,
                scopes TEXT,
                created_at DATETIME,
                updated_at DATETIME,
                CONSTRAINT uq_oauth_gateway_user UNIQUE (gateway_id, app_user_email),
                FOREIGN KEY(gateway_id) REFERENCES gateways(id) ON DELETE CASCADE,
                FOREIGN KEY(app_user_email) REFERENCES email_users(email) ON DELETE CASCADE
            )
            """
        )
    )
    conn.commit()


def _user_id_column(conn) -> dict:
    """Return the reflected user_id column definition."""
    return next(col for col in sa.inspect(conn).get_columns(TABLE_NAME) if col["name"] == "user_id")


class TestOAuthTokenUserIdColumn:
    """Model and migration coverage for the user_id width fix."""

    def test_model_user_id_is_text(self):
        """OAuthToken.user_id is unbounded Text, not VARCHAR(255)."""
        # Standard
        from mcpgateway.db import OAuthToken

        column_type = OAuthToken.__table__.c.user_id.type
        assert isinstance(column_type, sa.Text)
        assert getattr(column_type, "length", None) is None

    def test_migration_metadata_and_entrypoints(self):
        """Migration metadata follows the current head and exposes standard entrypoints."""
        module = importlib.import_module(MODULE_NAME)
        assert module.revision == REVISION
        assert module.down_revision == DOWN_REVISION
        assert len(pyinspect.signature(module.upgrade).parameters) == 0
        assert len(pyinspect.signature(module.downgrade).parameters) == 0

    def test_upgrade_widens_user_id_and_accepts_long_client_id(self):
        """upgrade() changes VARCHAR(255) to TEXT and stores a 293 character user_id."""
        engine = _make_engine()
        try:
            with engine.connect() as conn:
                _create_pre_migration_schema(conn)
                assert _user_id_column(conn)["type"].length == 255

                _run_upgrade(conn)

                assert isinstance(_user_id_column(conn)["type"], sa.Text)

                conn.execute(sa.text("INSERT INTO gateways (id) VALUES ('gateway-1')"))
                conn.execute(sa.text("INSERT INTO email_users (email) VALUES ('alice@example.com')"))
                conn.execute(
                    sa.text("INSERT INTO oauth_tokens (id, gateway_id, user_id, app_user_email, access_token) VALUES ('token-1', 'gateway-1', :user_id, 'alice@example.com', 'token-a')"),
                    {"user_id": LONG_CLIENT_ID},
                )
                stored = conn.execute(sa.text("SELECT user_id FROM oauth_tokens WHERE id = 'token-1'")).scalar_one()
                assert stored == LONG_CLIENT_ID
                assert len(stored) > 255
        finally:
            engine.dispose()

    def test_upgrade_is_idempotent(self):
        """A second upgrade run keeps the column as TEXT."""
        engine = _make_engine()
        try:
            with engine.connect() as conn:
                _create_pre_migration_schema(conn)
                _run_upgrade(conn)
                _run_upgrade(conn)
                assert isinstance(_user_id_column(conn)["type"], sa.Text)
        finally:
            engine.dispose()

    def test_downgrade_restores_varchar_and_is_idempotent(self):
        """downgrade() returns the column to VARCHAR(255)."""
        engine = _make_engine()
        try:
            with engine.connect() as conn:
                _create_pre_migration_schema(conn)
                _run_upgrade(conn)
                _run_downgrade(conn)
                column_type = _user_id_column(conn)["type"]
                assert not isinstance(column_type, sa.Text)
                assert column_type.length == 255
                _run_downgrade(conn)
                assert _user_id_column(conn)["type"].length == 255
        finally:
            engine.dispose()

    def test_downgrade_refuses_to_truncate_long_user_ids(self):
        """downgrade() raises when a stored user_id would not fit in VARCHAR(255)."""
        engine = _make_engine()
        try:
            with engine.connect() as conn:
                _create_pre_migration_schema(conn)
                _run_upgrade(conn)
                conn.execute(sa.text("INSERT INTO gateways (id) VALUES ('gateway-1')"))
                conn.execute(sa.text("INSERT INTO email_users (email) VALUES ('alice@example.com')"))
                conn.execute(
                    sa.text("INSERT INTO oauth_tokens (id, gateway_id, user_id, app_user_email, access_token) VALUES ('token-1', 'gateway-1', :user_id, 'alice@example.com', 'token-a')"),
                    {"user_id": LONG_CLIENT_ID},
                )
                conn.commit()

                with pytest.raises(RuntimeError) as exc_info:
                    _run_downgrade(conn)

                assert "Cannot downgrade" in str(exc_info.value)
                assert isinstance(_user_id_column(conn)["type"], sa.Text)
        finally:
            engine.dispose()

    def test_upgrade_and_downgrade_skip_when_oauth_tokens_missing(self):
        """Both directions exit cleanly when the table does not exist."""
        engine = _make_engine()
        try:
            with engine.connect() as conn:
                _run_upgrade(conn)
                _run_downgrade(conn)
                assert TABLE_NAME not in set(sa.inspect(conn).get_table_names())
        finally:
            engine.dispose()


class TestOAuthTokenUserIdMigrationPostgresql:
    """Validate PostgreSQL-specific Alembic operations."""

    def test_upgrade_alters_column_to_text_on_postgresql(self):
        """upgrade() uses op.alter_column without batch mode on PostgreSQL."""
        module = importlib.import_module(MODULE_NAME)
        fake_conn = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        inspector = SimpleNamespace(
            get_table_names=lambda: [TABLE_NAME],
            get_columns=lambda _table: [{"name": "user_id", "type": sa.String(length=255)}],
        )

        with (
            patch.object(module.op, "get_bind", return_value=fake_conn),
            patch.object(module.sa, "inspect", return_value=inspector),
            patch.object(module.op, "alter_column") as alter_column,
        ):
            module.upgrade()

        alter_column.assert_called_once()
        args, kwargs = alter_column.call_args
        assert args == (TABLE_NAME, "user_id")
        assert isinstance(kwargs["type_"], sa.Text)

    def test_upgrade_skips_when_already_text_on_postgresql(self):
        """upgrade() is a no-op when user_id is already TEXT."""
        module = importlib.import_module(MODULE_NAME)
        fake_conn = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        inspector = SimpleNamespace(
            get_table_names=lambda: [TABLE_NAME],
            get_columns=lambda _table: [{"name": "user_id", "type": sa.Text()}],
        )

        with (
            patch.object(module.op, "get_bind", return_value=fake_conn),
            patch.object(module.sa, "inspect", return_value=inspector),
            patch.object(module.op, "alter_column") as alter_column,
        ):
            module.upgrade()

        alter_column.assert_not_called()
