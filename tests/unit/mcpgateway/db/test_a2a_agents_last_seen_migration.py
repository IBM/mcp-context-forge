# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/db/test_a2a_agents_last_seen_migration.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the a2a_agents.last_seen Alembic migration.
"""

# Standard
import importlib
from pathlib import Path

# Third-Party
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

MODULE_NAME = "mcpgateway.alembic.versions.c3e5a7b9d1f2_add_last_seen_to_a2a_agents"
REVISION = "c3e5a7b9d1f2"  # pragma: allowlist secret
DOWN_REVISION = "8edbbca3e19d"  # pragma: allowlist secret
ALEMBIC_INI = Path(__file__).resolve().parents[4] / "mcpgateway" / "alembic.ini"


def _create_agents_table(conn: sa.engine.Connection) -> None:
    """Create the pre-migration a2a_agents table with a NOT NULL reachable column that defaults to 1, and one row."""
    conn.execute(sa.text("CREATE TABLE a2a_agents (id VARCHAR(36) PRIMARY KEY, reachable BOOLEAN NOT NULL DEFAULT 1)"))
    conn.execute(sa.text("INSERT INTO a2a_agents (id, reachable) VALUES ('a1', 1)"))


def _run(conn: sa.engine.Connection, function_name: str) -> None:
    """Run a migration function against the connection."""
    module = importlib.import_module(MODULE_NAME)
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, function_name)()


def _columns(conn: sa.engine.Connection) -> dict:
    """Return the current columns by name."""
    return {column["name"]: column for column in sa.inspect(conn).get_columns("a2a_agents")}


def test_alembic_has_a_single_head():
    """The migration follows the previous head and leaves one head."""
    module = importlib.import_module(MODULE_NAME)
    assert (module.revision, module.down_revision) == (REVISION, DOWN_REVISION)
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    assert len(script.get_heads()) == 1


def test_upgrade_adds_last_seen_and_clears_reachable_and_is_idempotent():
    """Existing agents become unobserved, and a second run changes nothing."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_agents_table(conn)
        _run(conn, "upgrade")
        _run(conn, "upgrade")
        columns = _columns(conn)
        assert columns["last_seen"]["nullable"] is True
        assert columns["reachable"]["nullable"] is True
        assert conn.execute(sa.text("SELECT reachable FROM a2a_agents WHERE id = 'a1'")).scalar() is None


def test_upgrade_finishes_a_partly_applied_migration():
    """A rerun after last_seen exists still relaxes reachable and clears the values that have no observation time."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_agents_table(conn)
        conn.execute(sa.text("ALTER TABLE a2a_agents ADD COLUMN last_seen DATETIME"))
        _run(conn, "upgrade")
        assert _columns(conn)["reachable"]["nullable"] is True
        assert conn.execute(sa.text("SELECT reachable FROM a2a_agents WHERE id = 'a1'")).scalar() is None
        conn.execute(sa.text("INSERT INTO a2a_agents (id, reachable) VALUES ('a2', NULL)"))


def test_upgrade_keeps_an_observation_that_has_a_time():
    """A row with last_seen came from an observation, so a rerun keeps its value."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_agents_table(conn)
        _run(conn, "upgrade")
        conn.execute(sa.text("UPDATE a2a_agents SET reachable = 0, last_seen = '2026-01-01 00:00:00' WHERE id = 'a1'"))
        _run(conn, "upgrade")
        assert conn.execute(sa.text("SELECT reachable FROM a2a_agents WHERE id = 'a1'")).scalar() == 0


def test_downgrade_restores_the_not_null_constraint():
    """The downgrade fills null values, drops last_seen, and makes reachable NOT NULL again."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_agents_table(conn)
        _run(conn, "upgrade")
        _run(conn, "downgrade")
        columns = _columns(conn)
        assert "last_seen" not in columns
        assert columns["reachable"]["nullable"] is False
        assert "1" in str(columns["reachable"]["default"])
        assert conn.execute(sa.text("SELECT reachable FROM a2a_agents WHERE id = 'a1'")).scalar() == 1
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(sa.text("INSERT INTO a2a_agents (id, reachable) VALUES ('a2', NULL)"))


def test_migration_skips_a_missing_table():
    """Both directions do nothing when the table does not exist."""
    with sa.create_engine("sqlite://").begin() as conn:
        _run(conn, "upgrade")
        _run(conn, "downgrade")
        assert not sa.inspect(conn).get_table_names()
