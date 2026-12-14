# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/db/test_a2a_tasks_caller_path_migration.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the caller_path migration of a2a_tasks (#7809).
"""

# Standard
import importlib
from pathlib import Path

# Third-Party
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import sqlalchemy as sa

MODULE_NAME = "mcpgateway.alembic.versions.d4a6b8c0e2f4_add_caller_path_to_a2a_tasks"
REVISION = "d4a6b8c0e2f4"  # pragma: allowlist secret
ALEMBIC_INI = Path(__file__).resolve().parents[4] / "mcpgateway" / "alembic.ini"


def _create_tasks_table(conn: sa.engine.Connection) -> None:
    """Create the pre-migration a2a_tasks table with one task."""
    conn.execute(sa.text("CREATE TABLE a2a_tasks (id VARCHAR(36) PRIMARY KEY, a2a_agent_id VARCHAR(36) NOT NULL, task_id VARCHAR(255) NOT NULL, state VARCHAR(50) NOT NULL)"))
    conn.execute(sa.text("INSERT INTO a2a_tasks (id, a2a_agent_id, task_id, state) VALUES ('r1', 'a1', 't1', 'working')"))


def _run(conn: sa.engine.Connection, function_name: str) -> None:
    """Run a migration function against the connection."""
    module = importlib.import_module(MODULE_NAME)
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, function_name)()


def _columns(conn: sa.engine.Connection) -> dict:
    """Return the a2a_tasks columns by name."""
    return {column["name"]: column for column in sa.inspect(conn).get_columns("a2a_tasks")}


def test_migration_extends_a_single_chain():
    """The revision joins the chain and leaves one head."""
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    assert len(script.get_heads()) == 1
    assert REVISION in {revision.revision for revision in script.walk_revisions()}
    module = importlib.import_module(MODULE_NAME)
    assert module.down_revision in {revision.revision for revision in script.walk_revisions()}


def test_upgrade_adds_a_nullable_column_and_old_rows_keep_no_value():
    """A task row that exists before the migration has no entry point afterwards."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_tasks_table(conn)

        _run(conn, "upgrade")

        column = _columns(conn)["caller_path"]
        assert column["nullable"] is True and column["type"].length == 20
        assert conn.execute(sa.text("SELECT task_id, caller_path FROM a2a_tasks")).all() == [("t1", None)]


def test_upgrade_is_idempotent_and_keeps_a_recorded_value():
    """A second run changes nothing and does not clear a value."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_tasks_table(conn)
        _run(conn, "upgrade")
        conn.execute(sa.text("UPDATE a2a_tasks SET caller_path = 'tool'"))

        _run(conn, "upgrade")

        assert conn.execute(sa.text("SELECT caller_path FROM a2a_tasks")).scalar() == "tool"


def test_upgrade_skips_a_missing_table():
    """The upgrade does nothing when the table does not exist."""
    with sa.create_engine("sqlite://").begin() as conn:
        _run(conn, "upgrade")
        assert not sa.inspect(conn).get_table_names()


def test_downgrade_drops_the_column_keeps_the_rows_and_is_idempotent():
    """The downgrade removes the column, leaves the task rows, and a second run changes nothing."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_tasks_table(conn)
        _run(conn, "upgrade")

        _run(conn, "downgrade")
        _run(conn, "downgrade")

        assert "caller_path" not in _columns(conn)
        assert conn.execute(sa.text("SELECT task_id FROM a2a_tasks")).scalar() == "t1"


def test_downgrade_skips_a_missing_table():
    """The downgrade does nothing when the table does not exist."""
    with sa.create_engine("sqlite://").begin() as conn:
        _run(conn, "downgrade")
        assert not sa.inspect(conn).get_table_names()
