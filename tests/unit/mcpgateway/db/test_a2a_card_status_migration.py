# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/db/test_a2a_card_status_migration.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the Alembic migration that adds card status and drift flags to the A2A tables.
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

MODULE_NAME = "mcpgateway.alembic.versions.c4e8a1d7f2b9_add_card_status_and_drift_flags_to_a2a"
REVISION = "c4e8a1d7f2b9"  # pragma: allowlist secret
DOWN_REVISION = "b9d2f4a6c8e1"  # pragma: allowlist secret
ALEMBIC_INI = Path(__file__).resolve().parents[4] / "mcpgateway" / "alembic.ini"
INDEX = "uq_a2a_agent_cards_one_pending_public"


def _create_tables(conn: sa.engine.Connection) -> None:
    """Create the pre-migration tables with one card row and one agent row."""
    conn.execute(sa.text("CREATE TABLE a2a_agents (id VARCHAR(36) PRIMARY KEY, name VARCHAR(255) NOT NULL)"))
    conn.execute(sa.text("CREATE TABLE a2a_agent_cards (id VARCHAR(36) PRIMARY KEY, a2a_agent_id VARCHAR(36) NOT NULL, version INTEGER NOT NULL, kind VARCHAR(20) NOT NULL DEFAULT 'public')"))
    conn.execute(sa.text("INSERT INTO a2a_agents (id, name) VALUES ('agent-1', 'weather')"))
    conn.execute(sa.text("INSERT INTO a2a_agent_cards (id, a2a_agent_id, version) VALUES ('c1', 'agent-1', 1)"))


def _run(conn: sa.engine.Connection, function_name: str) -> None:
    """Run a migration function against the connection."""
    module = importlib.import_module(MODULE_NAME)
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, function_name)()


def _columns(conn: sa.engine.Connection, table: str) -> set[str]:
    """Return the current column names of a table."""
    return {column["name"] for column in sa.inspect(conn).get_columns(table)}


def _indexes(conn: sa.engine.Connection) -> set[str]:
    """Return the index names of the cards table."""
    return {index["name"] for index in sa.inspect(conn).get_indexes("a2a_agent_cards")}


def test_alembic_has_a_single_head():
    """The migration follows the previous head and leaves one head."""
    module = importlib.import_module(MODULE_NAME)
    assert (module.revision, module.down_revision) == (REVISION, DOWN_REVISION)
    assert len(ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_heads()) == 1


def test_upgrade_adds_columns_and_marks_existing_rows_applied():
    """A fresh database gets the status column, the flags and the pending index."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_tables(conn)
        _run(conn, "upgrade")
        assert "status" in _columns(conn, "a2a_agent_cards")
        assert {"drifted", "unverified"} <= _columns(conn, "a2a_agents")
        assert INDEX in _indexes(conn)
        assert conn.execute(sa.text("SELECT status FROM a2a_agent_cards WHERE id = 'c1'")).scalar() == "applied"
        assert conn.execute(sa.text("SELECT drifted, unverified FROM a2a_agents")).one() == (0, 0)


def test_upgrade_is_idempotent_when_the_columns_exist():
    """A second run changes nothing and does not fail."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_tables(conn)
        _run(conn, "upgrade")
        _run(conn, "upgrade")
        assert INDEX in _indexes(conn)


def test_upgrade_skips_missing_tables():
    """The upgrade does nothing when the tables do not exist."""
    with sa.create_engine("sqlite://").begin() as conn:
        _run(conn, "upgrade")
        assert not sa.inspect(conn).get_table_names()


def test_pending_index_allows_one_pending_public_card():
    """The index rejects a second pending public card and allows one pending card per kind."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_tables(conn)
        _run(conn, "upgrade")
        conn.execute(sa.text("INSERT INTO a2a_agent_cards (id, a2a_agent_id, version, status) VALUES ('c2', 'agent-1', 2, 'pending')"))
        conn.execute(sa.text("INSERT INTO a2a_agent_cards (id, a2a_agent_id, version, kind, status) VALUES ('c3', 'agent-1', 3, 'extended', 'pending')"))
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(sa.text("INSERT INTO a2a_agent_cards (id, a2a_agent_id, version, status) VALUES ('c4', 'agent-1', 4, 'pending')"))


def test_downgrade_deletes_cards_that_are_not_applied_and_drops_columns():
    """The previous code reads the highest version as current, so unapproved cards must go."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_tables(conn)
        _run(conn, "upgrade")
        for card_id, version, status in (("c2", 2, "rejected"), ("c3", 3, "superseded"), ("c4", 4, "pending")):
            conn.execute(sa.text("INSERT INTO a2a_agent_cards (id, a2a_agent_id, version, status) VALUES (:i, 'agent-1', :v, :s)"), {"i": card_id, "v": version, "s": status})

        _run(conn, "downgrade")

        assert "status" not in _columns(conn, "a2a_agent_cards")
        assert not {"drifted", "unverified"} & _columns(conn, "a2a_agents")
        assert INDEX not in _indexes(conn)
        assert [row[0] for row in conn.execute(sa.text("SELECT id FROM a2a_agent_cards"))] == ["c1"]


def test_downgrade_is_idempotent_and_skips_missing_tables():
    """A second downgrade and a downgrade without the tables both do nothing."""
    with sa.create_engine("sqlite://").begin() as conn:
        _run(conn, "downgrade")
        _create_tables(conn)
        _run(conn, "upgrade")
        _run(conn, "downgrade")
        _run(conn, "downgrade")
        assert "status" not in _columns(conn, "a2a_agent_cards")
