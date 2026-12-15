# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/db/test_a2a_task_auth_sensitive_migration.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the Alembic migration that adds the withheld-content flag to the A2A tasks.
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

MODULE_NAME = "mcpgateway.alembic.versions.e5b7d9f1a3c6_add_auth_sensitive_to_a2a_tasks"
REVISION = "e5b7d9f1a3c6"  # pragma: allowlist secret
DOWN_REVISION = "d7a3c5e9b1f4"  # pragma: allowlist secret
ALEMBIC_INI = Path(__file__).resolve().parents[4] / "mcpgateway" / "alembic.ini"


def _create_table(conn: sa.engine.Connection) -> None:
    """Create the pre-migration table with one task row."""
    conn.execute(sa.text("CREATE TABLE a2a_tasks (id VARCHAR(36) PRIMARY KEY, a2a_agent_id VARCHAR(36) NOT NULL, task_id VARCHAR(255) NOT NULL)"))
    conn.execute(sa.text("INSERT INTO a2a_tasks (id, a2a_agent_id, task_id) VALUES ('row-1', 'agent-1', 'task-1')"))


def _run(conn: sa.engine.Connection, function_name: str) -> None:
    """Run a migration function against the connection."""
    module = importlib.import_module(MODULE_NAME)
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, function_name)()


def _columns(conn: sa.engine.Connection) -> set[str]:
    """Return the current column names of the tasks table."""
    return {column["name"] for column in sa.inspect(conn).get_columns("a2a_tasks")}


def test_alembic_has_a_single_head():
    """The migration follows the previous head, and the repository keeps one head that includes it."""
    module = importlib.import_module(MODULE_NAME)
    assert (module.revision, module.down_revision) == (REVISION, DOWN_REVISION)
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    heads = script.get_heads()
    assert len(heads) == 1
    assert REVISION in {revision.revision for revision in script.walk_revisions(base="base", head=heads[0])}


def test_upgrade_adds_a_not_null_column_that_is_false_for_existing_rows():
    """A task stored before the column counts as never withheld."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_table(conn)
        _run(conn, "upgrade")
        assert "auth_sensitive" in _columns(conn)
        column = next(c for c in sa.inspect(conn).get_columns("a2a_tasks") if c["name"] == "auth_sensitive")
        assert column["nullable"] is False
        assert not conn.execute(sa.text("SELECT auth_sensitive FROM a2a_tasks WHERE id = 'row-1'")).scalar()


def test_upgrade_is_idempotent():
    """A second run changes nothing and keeps a stored true value."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_table(conn)
        _run(conn, "upgrade")
        conn.execute(sa.text("UPDATE a2a_tasks SET auth_sensitive = 1"))
        _run(conn, "upgrade")
        assert conn.execute(sa.text("SELECT auth_sensitive FROM a2a_tasks")).scalar() == 1


def test_upgrade_and_downgrade_skip_a_missing_table():
    """Both directions do nothing when the table does not exist."""
    with sa.create_engine("sqlite://").begin() as conn:
        _run(conn, "upgrade")
        _run(conn, "downgrade")
        assert not sa.inspect(conn).get_table_names()


def test_downgrade_drops_the_column_keeps_the_rows_and_can_run_twice():
    """The downgrade removes the flag and keeps the task rows."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_table(conn)
        _run(conn, "upgrade")
        _run(conn, "downgrade")
        assert "auth_sensitive" not in _columns(conn)
        assert conn.execute(sa.text("SELECT COUNT(*) FROM a2a_tasks")).scalar() == 1
        _run(conn, "downgrade")
